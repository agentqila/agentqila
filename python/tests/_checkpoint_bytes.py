"""The compile checkpoint's bytes from the outside, for the checkpoint fault, isolation and no-content tests: a small
pure-Python BLAKE3 (hash and keyed mode, any length; the standard library has none and the suite adds no dependency
for it; checked against the published vectors and the Rust digests in `test_checkpoint_faults.py`), and the local
store's record format (cc-checkpoint file.rs, plan section 7 Task 4), to forge records with a valid MAC as a writer
holding the key would."""
from __future__ import annotations

_IV = (0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A, 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19)
_PERM = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
_CHUNK_START, _CHUNK_END, _PARENT, _ROOT, _KEYED = 1, 2, 4, 8, 16
_M = 0xFFFFFFFF


def _compress(cv, m, counter: int, block_len: int, flags: int) -> list:
    s = list(cv) + list(_IV[:4]) + [counter & _M, (counter >> 32) & _M, block_len, flags]
    m = list(m)

    def g(a, b, c, d, x, y):
        s[a] = (s[a] + s[b] + x) & _M
        v = s[d] ^ s[a]
        s[d] = ((v >> 16) | (v << 16)) & _M
        s[c] = (s[c] + s[d]) & _M
        v = s[b] ^ s[c]
        s[b] = ((v >> 12) | (v << 20)) & _M
        s[a] = (s[a] + s[b] + y) & _M
        v = s[d] ^ s[a]
        s[d] = ((v >> 8) | (v << 24)) & _M
        s[c] = (s[c] + s[d]) & _M
        v = s[b] ^ s[c]
        s[b] = ((v >> 7) | (v << 25)) & _M

    for r in range(7):
        g(0, 4, 8, 12, m[0], m[1])
        g(1, 5, 9, 13, m[2], m[3])
        g(2, 6, 10, 14, m[4], m[5])
        g(3, 7, 11, 15, m[6], m[7])
        g(0, 5, 10, 15, m[8], m[9])
        g(1, 6, 11, 12, m[10], m[11])
        g(2, 7, 8, 13, m[12], m[13])
        g(3, 4, 9, 14, m[14], m[15])
        if r < 6:
            m = [m[i] for i in _PERM]
    return [s[i] ^ s[i + 8] for i in range(8)]


def _words(block: bytes) -> list:
    block = block.ljust(64, b"\0")
    return [int.from_bytes(block[i:i + 4], "little") for i in range(0, 64, 4)]


def blake3(data: bytes, key: bytes = None) -> bytes:
    """BLAKE3 of `data` (32 bytes); keyed mode with a 32-byte `key`."""
    if key is None:
        k, extra = list(_IV), 0
    else:
        assert len(key) == 32
        k, extra = [int.from_bytes(key[i:i + 4], "little") for i in range(0, 32, 4)], _KEYED

    def chunk_cv(chunk: bytes, counter: int, root: bool) -> list:
        blocks = [chunk[i:i + 64] for i in range(0, len(chunk), 64)] or [b""]
        cv = k
        for i, block in enumerate(blocks):
            flags = extra | (_CHUNK_START if i == 0 else 0) | (_CHUNK_END if i == len(blocks) - 1 else 0)
            if root and i == len(blocks) - 1:
                flags |= _ROOT
            cv = _compress(cv, _words(block), counter, len(block), flags)
        return cv

    chunks = [data[i:i + 1024] for i in range(0, len(data), 1024)] or [b""]
    if len(chunks) == 1:
        cv = chunk_cv(chunks[0], 0, True)
    else:
        cvs = [chunk_cv(c, i, False) for i, c in enumerate(chunks)]

        def subtree(lo: int, hi: int, root: bool) -> list:
            if hi - lo == 1:
                return cvs[lo]
            left = 1 << ((hi - lo - 1).bit_length() - 1)  # the largest power of two below the chunk count
            block = subtree(lo, lo + left, False) + subtree(lo + left, hi, False)
            return _compress(k, block, 0, 64, extra | _PARENT | (_ROOT if root else 0))

        cv = subtree(0, len(cvs), True)
    return b"".join(w.to_bytes(4, "little") for w in cv)


def field(x: bytes) -> bytes:
    """The checkpoint's digest framing of one part: u64-LE length, then the bytes."""
    return len(x).to_bytes(8, "little") + x


def keyed16(key: bytes, domain: str, *parts: bytes) -> bytes:
    """`cc_checkpoint` keyed digest: BLAKE3-keyed over field(domain) ‖ field(part)…, first 16 bytes."""
    return blake3(field(domain.encode()) + b"".join(field(p) for p in parts), key)[:16]


MAGIC = b"CCCKPT\0\x01"
SYNC = b"ccR1"
BODY_FIXED = 1 + 16 + 16 + 4 + 4 + 2  # kind, compat, scope id, last_used, expires, ws_len
KIND_HEADER, KIND_PINS, KIND_SEEN = 0, 1, 2


def records(b: bytes) -> list:
    """[(start, end, kind, compat, scope_id, last_used, expires, ws, payload)] of a well-formed store file."""
    assert b[:8] == MAGIC
    out, pos = [], 8
    while pos < len(b):
        assert b[pos:pos + 4] == SYNC
        n = int.from_bytes(b[pos + 4:pos + 8], "little")
        x = b[pos + 12:pos + 12 + n]
        ws_len = int.from_bytes(x[41:43], "little")
        end = pos + 12 + n + 16
        out.append((pos, end, x[0], x[1:17], x[17:33], int.from_bytes(x[33:37], "little"),
                    int.from_bytes(x[37:41], "little"), x[43:43 + ws_len].decode(), x[43 + ws_len:]))
        pos = end
    return out


def encode(key: bytes, kind: int, compat: bytes, sid: bytes, last_used: int, expires: int, ws: str,
           payload: bytes) -> bytes:
    """One record: sync, len, !len, body, keyed MAC over len ..= payload."""
    wsb = ws.encode()
    n = BODY_FIXED + len(wsb) + len(payload)
    body = (n.to_bytes(4, "little") + (n ^ 0xFFFFFFFF).to_bytes(4, "little") + bytes([kind]) + compat + sid
            + last_used.to_bytes(4, "little") + expires.to_bytes(4, "little") + len(wsb).to_bytes(2, "little")
            + wsb + payload)
    return SYNC + body + keyed16(key, "mac", body)


def rewrite(path, key_hex: str, change) -> int:
    """Re-encode every record of the store file `path` (header included) with `change(fields) -> fields`, the MAC
    recomputed under `key_hex`. Fields: kind, compat, sid, last_used, expires, ws, payload. Returns the records
    changed."""
    from pathlib import Path
    path = Path(path)
    key = bytes.fromhex(key_hex)
    out, changed = bytearray(MAGIC), 0
    for (_s, _e, kind, compat, sid, lu, exp, ws, payload) in records(path.read_bytes()):
        f = dict(kind=kind, compat=compat, sid=sid, last_used=lu, expires=exp, ws=ws, payload=payload)
        new = change(dict(f))
        changed += new != f
        out += encode(key, new["kind"], new["compat"], new["sid"], new["last_used"], new["expires"], new["ws"],
                      new["payload"])
    path.write_bytes(bytes(out))
    return changed
