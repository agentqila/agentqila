"""Warm-path budgets of attachment observation (spec section 9). Run with -m perf."""
import base64
import json
import os
import struct
import time

import pytest

from context_compiler import _core

pytestmark = pytest.mark.perf


def _p(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))]


def _time(o, body, n):
    ts = []
    for _ in range(n):
        t = time.perf_counter()
        o.observe_request(body, "anthropic", "anthropic", "claude-opus-4-6", "local", "a")
        ts.append((time.perf_counter() - t) * 1000)
    return _p(ts, 0.5), _p(ts, 0.99)


def _png_bytes(n):
    return b"\x89PNG\r\n\x1a\n\0\0\0\x0dIHDR" + struct.pack(">II", 3000, 2000) + bytes(9) + os.urandom(n - 33)


def _image_block(raw):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(raw).decode()}}


def test_a_text_only_request_costs_almost_nothing():
    o = _core.AttachmentObserver(os.urandom(32))
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x" * 200_000}]}).encode()
    p50, p99 = _time(o, body, 500)
    assert p50 < 0.05 and p99 < 0.2, (p50, p99)


def test_one_5_mb_image():
    o = _core.AttachmentObserver(os.urandom(32))
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": [_image_block(_png_bytes(5_000_000))]}]})
    p50, p99 = _time(o, body.encode(), 40)
    assert p50 < 20 and p99 < 30, (p50, p99)


def test_twenty_1_mb_images():
    o = _core.AttachmentObserver(os.urandom(32))
    raw = _png_bytes(1_000_000)
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": [_image_block(raw)] * 20}]}).encode()
    p50, p99 = _time(o, body, 20)
    assert p99 < 120 and len(body) / 1e6 / (p50 / 1000) >= 250, (p50, p99)
