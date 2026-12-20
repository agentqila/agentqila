"""Proxy hardening Task 12 (H10): with the database down, the privacy settings read never blocks every request."""
import time

from context_compiler import privacy_mode as pm


def test_a_failed_read_backs_off_and_keeps_the_last_known():
    calls = []

    def down():
        calls.append(time.monotonic())
        raise TimeoutError("pool timeout")

    r = pm.PrivacyResolver(down, ttl=60.0)
    first = r.settings()
    for _ in range(50):
        assert r.settings() == first
    assert len(calls) == 1  # one attempt per TTL, never one per request
