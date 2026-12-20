"""Canaries: unique markers per (run, path, class), their encoding variants, and the matcher that finds them.

A canary is `CCNRY:<CLASS>:<R>` with R 20 random base32 characters (A-Z, 2-7), so it is unique per run and per
path. PII canaries are shaped like the real thing (an email whose local part carries R, a phone number, an SSN);
the SECRET canary is key-shaped (`sk-ant-api03-<R>...`) so the secret scrubber must catch it.

The matcher works on bytes and finds a canary when ANY run of >= WINDOW (12) characters of its random part appears
(so a 200- or 1000-character clip that keeps the start of a canary is still a hit), in any of these encodings:
plain (also lower / upper / mixed case), URL-encoded, JSON-escaped (identical to plain for these ASCII canaries; the
`CCNRY%3A` form marks a URL-encoded copy), base64 at any alignment, UTF-16LE / UTF-16BE and hex (lower or upper).
The low-entropy PII values (phone, SSN) are matched exactly (formatted and digits-only).

`CCNRY:` followed by a class name, with too little of R left to attribute it, is still reported (path unknown):
it is canary-derived text all the same.

Reports never show a canary beyond its first 4 characters (`redact`)."""
from __future__ import annotations

import base64
import binascii
import dataclasses
import json
import re
import secrets
import urllib.parse

WINDOW = 12
R_LEN = 20
_B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
CLASSES = ("SECRET", "PII", "PROMPT", "TOOL_ARG", "TOOL_RESULT", "RESPONSE", "HEADER", "ERROR")
#: Classes a redacting store must remove (pattern-based redaction targets these); markers of the other classes are
#: ordinary text a Standard (redacted) store may keep.
REDACTION_TARGETS = ("SECRET", "PII")
VARIANTS = ("plain", "lower", "upper", "mixed", "url", "json", "base64", "utf16le", "utf16be", "hex")


def redact(value: str) -> str:
    """The only form a canary may take in a report: its first 4 characters."""
    return (str(value)[:4] + "…") if value else ""


def _rand(n=R_LEN) -> str:
    return "".join(secrets.choice(_B32) for _ in range(n))


@dataclasses.dataclass(frozen=True)
class Canary:
    cid: str            # stable id within the run: <path>/<class>[/<shape>]
    path: str
    cls: str
    shape: str          # marker | key | email | phone | ssn
    value: str          # the exact text placed in the traffic
    r: str = ""         # the random part (empty for exact-match shapes)

    @property
    def exact(self) -> bool:
        return not self.r

    def safe(self) -> dict:
        return {"cid": self.cid, "path": self.path, "cls": self.cls, "shape": self.shape,
                "prefix": redact(self.value)}


def make(path: str, cls: str, shape: str = "marker") -> Canary:
    r = _rand()
    if cls == "SECRET":
        # Anthropic key shape: sk-ant-api03- + 95 url-safe chars + AA; R is inside the body
        body = (r + secrets.token_hex(40))[:93]
        return Canary(f"{path}/{cls}", path, cls, "key", f"sk-ant-api03-{body}AA", r)
    if cls == "PII" and shape == "email":
        return Canary(f"{path}/{cls}/email", path, cls, "email", f"ccnry.{r.lower()}@example.org", r)
    if cls == "PII" and shape == "phone":
        d = "".join(secrets.choice("0123456789") for _ in range(7))
        return Canary(f"{path}/{cls}/phone", path, cls, "phone", f"(415) {d[:3]}-{d[3:]}", "")
    if cls == "PII" and shape == "ssn":
        d = "".join(secrets.choice("123456789") for _ in range(9))
        return Canary(f"{path}/{cls}/ssn", path, cls, "ssn", f"{d[:3]}-{d[3:5]}-{d[5:]}", "")
    return Canary(f"{path}/{cls}", path, cls, "marker", f"CCNRY:{cls}:{r}", r)


class CanarySet:
    """Every canary of one run, by path. `for_path(path)` returns {class: value, 'PII_EMAIL', 'PII_PHONE',
    'PII_SSN'} to put into that path's traffic."""

    def __init__(self):
        self.canaries: list[Canary] = []
        self._by_path: dict = {}

    def for_path(self, path: str) -> dict:
        if path in self._by_path:
            return self._by_path[path]
        out = {}
        for cls in CLASSES:
            if cls == "PII":
                for shape in ("email", "phone", "ssn"):
                    c = make(path, cls, shape)
                    self.canaries.append(c)
                    out[f"PII_{shape.upper()}"] = c.value
                out["PII"] = f"{out['PII_EMAIL']} {out['PII_PHONE']} SSN {out['PII_SSN']}"
            else:
                c = make(path, cls)
                self.canaries.append(c)
                out[cls] = c.value
        self._by_path[path] = out
        return out

    def matcher(self) -> "Matcher":
        return Matcher(self.canaries)


@dataclasses.dataclass
class Hit:
    cid: str            # canary id, or "?/<CLASS>" for an unattributed fragment
    path: str
    cls: str
    variant: str
    offset: int

    def key(self):
        return (self.cid, self.variant)


_RUN = re.compile(rb"[a-z2-7]{%d,}" % WINDOW)                     # on a lower-cased haystack
_U16LE = re.compile(rb"(?:[A-Za-z2-7]\x00){%d,}" % WINDOW)
_U16BE = re.compile(rb"(?:\x00[A-Za-z2-7]){%d,}" % WINDOW)
_HEX = re.compile(rb"(?:[0-9a-fA-F]{2}){%d,}" % WINDOW)
_B64 = re.compile(rb"[A-Za-z0-9+/_-]{16,}={0,2}")
_FRAG = re.compile(rb"ccnry(?::|%3a)(secret|pii|prompt|tool_arg|tool_result|response|header|error)", re.I)


class Matcher:
    def __init__(self, canaries):
        self.canaries = list(canaries)
        self.windows: dict = {}  # lower-cased 12-char window of R -> canary
        self.exact: list = []    # (needle bytes, canary)
        for c in self.canaries:
            if c.r:
                rl = c.r.lower()
                for i in range(len(rl) - WINDOW + 1):
                    self.windows[rl[i:i + WINDOW].encode()] = c
            else:
                self.exact.append((c.value.encode(), c))
                digits = re.sub(r"\D", "", c.value)
                self.exact.append((digits.encode(), c))

    # ── plain-text core: find R windows in a lower-cased byte string ──
    def _windows_in(self, low: bytes):
        """[(canary, start, end)] of every R run found (one hit per run and canary)."""
        out = []
        for m in _RUN.finditer(low):
            run, seen = m.group(), set()
            for i in range(len(run) - WINDOW + 1):
                c = self.windows.get(run[i:i + WINDOW])
                if c is not None and c.cid not in seen:
                    seen.add(c.cid)
                    out.append((c, m.start() + i, m.end()))
        return out

    def scan(self, data) -> list:
        """Every canary hit in `data` (bytes or str), one per (canary, variant)."""
        if data is None:
            return []
        if isinstance(data, str):
            data = data.encode("utf-8", "surrogatepass")
        hits, seen = [], set()

        def add(c, variant, off):
            k = (c.cid, variant)
            if k not in seen:
                seen.add(k)
                hits.append(Hit(c.cid, c.path, c.cls, variant, off))

        low = data.lower()
        for c, s, _e in self._windows_in(low):
            orig = data[s:s + WINDOW].decode("latin-1")
            canon = c.r if c.shape != "email" else c.r.lower()
            if orig in canon:
                v = "plain"
            elif orig == orig.lower():
                v = "lower"
            elif orig == orig.upper():
                v = "upper"
            else:
                v = "mixed"
            ctx = low[max(0, s - 40):s]
            if b"%3a" in ctx or b"%40" in low[s:s + 40]:
                v = "url"
            elif b"\\u" in ctx[-12:] or b'\\"' in ctx[-6:]:
                v = "json"
            add(c, v, s)
        # LE and BE runs overlap by one byte on the same data: the run that starts first is the real encoding
        u16 = {}
        for rx, enc, variant in ((_U16LE, "utf-16-le", "utf16le"), (_U16BE, "utf-16-be", "utf16be")):
            for m in rx.finditer(data):
                for c, _s, _e in self._windows_in(m.group().decode(enc, "replace").lower().encode()):
                    if c.cid not in u16 or m.start() < u16[c.cid][2]:
                        u16[c.cid] = (c, variant, m.start())
        for c, variant, off in u16.values():
            add(c, variant, off)
        for m in _HEX.finditer(data):
            g = m.group()
            for shift in (0, 1):
                part = g[shift:]
                part = part[:len(part) // 2 * 2]
                try:
                    dec = binascii.unhexlify(part)
                except (binascii.Error, ValueError):
                    continue
                for c, _s, _e in self._windows_in(dec.lower()):
                    add(c, "hex", m.start())
        for m in _B64.finditer(data):
            g = m.group().rstrip(b"=").replace(b"-", b"+").replace(b"_", b"/")
            for shift in range(4):
                part = g[shift:]
                part = part[:len(part) // 4 * 4]
                if len(part) < 16:
                    continue
                try:
                    dec = base64.b64decode(part, validate=True)
                except (binascii.Error, ValueError):
                    continue
                for c, _s, _e in self._windows_in(dec.lower()):
                    add(c, "base64", m.start())
        for needle, c in self.exact:
            i = data.find(needle)
            if i >= 0 and not _digit_neighbour(data, i, len(needle)):
                add(c, "plain", i)
        attributed = {h.offset for h in hits}
        for m in _FRAG.finditer(data):
            # a canary head whose R part was clipped below WINDOW characters (or mangled): canary-derived all the same
            if any(m.start() <= o <= m.end() + 8 for o in attributed):
                continue
            cls = m.group(1).decode().upper()
            k = (f"?/{cls}", "fragment")
            if k not in seen:
                seen.add(k)
                hits.append(Hit(f"?/{cls}", "?", cls, "fragment", m.start()))
        return hits


def _digit_neighbour(data: bytes, i: int, n: int) -> bool:
    """An exact low-entropy match inside a longer digit run is not a match."""
    before = data[i - 1:i] if i > 0 else b""
    after = data[i + n:i + n + 1]
    return before.isdigit() or after.isdigit()


def encode(value: str, variant: str) -> bytes:
    """The canary in one encoding variant (used by the tests and to plant canaries)."""
    b = value.encode()
    if variant == "plain":
        return b
    if variant == "lower":
        return value.lower().encode()
    if variant == "upper":
        return value.upper().encode()
    if variant == "mixed":
        return "".join(ch.lower() if i % 2 else ch.upper() for i, ch in enumerate(value)).encode()
    if variant == "url":
        return urllib.parse.quote(value, safe="").encode()
    if variant == "json":
        return json.dumps(value)[1:-1].encode()
    if variant == "base64":
        return base64.b64encode(b)
    if variant == "utf16le":
        return value.encode("utf-16-le")
    if variant == "utf16be":
        return value.encode("utf-16-be")
    if variant == "hex":
        return b.hex().encode()
    raise ValueError(variant)
