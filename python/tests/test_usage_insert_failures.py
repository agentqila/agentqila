"""A failed cc_llm_usage insert is counted (/__cc_status.usage_insert_failures) and logged, and never raised."""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

from test_cc_proxy_stream_observer import proxy  # noqa: F401  (the module-scoped fixture that loads cc_proxy)

_ = (os, sys, Path, pytest)


def test_a_failing_usage_insert_is_counted_and_the_request_goes_on(proxy, monkeypatch):  # noqa: F811
    done = threading.Event()

    class Sink:
        def emit_llm_usage(self, row):
            try:
                raise RuntimeError("database is down")
            finally:
                done.set()

    monkeypatch.setattr(proxy, "pg_sink", Sink())
    before = proxy._usage_insert_status()["count"]
    proxy._record_llm_usage({"route": "messages", "model": "claude-sonnet-5-5", "family": "anthropic"},
                            {"input_tokens": 10, "output_tokens": 5})
    assert done.wait(5)
    for _ in range(100):  # the writer thread counts after the sink raised
        if proxy._usage_insert_status()["count"] > before:
            break
        threading.Event().wait(0.05)
    st = proxy._usage_insert_status()
    assert st["count"] == before + 1 and st["last_type"] == "RuntimeError"  # a type name, never the message


def test_the_counter_never_raises_whatever_it_is_given(proxy):  # noqa: F811
    proxy._note_usage_insert_failure(object(), None)  # not even an exception: still no raise
