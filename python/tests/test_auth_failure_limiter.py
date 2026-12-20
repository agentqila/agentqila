"""C3 R3 Task 13 fix round 1, without Postgres: the proxy's auth failure limiter across replicas.

- `identity.limit_key`: the socket peer unless CC_TRUSTED_PROXIES names it; from a trusted peer the rightmost
  X-Forwarded-For entry that is not itself trusted, else per credential (a balancer never blocks everyone).
- `identity.SharedFailureLimiter`: the replica's own cc-catalog limiter plus the shared window book; blocked once the
  failures of every replica reach the limit; fails closed when the book cannot answer.
- `WorkspaceTokenResolver.resolve` keys its failures that way, and the proxy gives it a book of its own."""
from __future__ import annotations

import json

import pytest

import proxy_session as ps
from context_compiler import catalog, identity, scale

TRUSTED = identity.trusted_proxies("10.0.0.5, 10.0.1.0/24, ::1")


def test_trusted_proxies_parses_addresses_and_cidrs_and_skips_junk(caplog):
    nets = identity.trusted_proxies("10.0.0.5,not-an-ip, 192.168.0.0/16 ,,")
    assert [str(n) for n in nets] == ["10.0.0.5/32", "192.168.0.0/16"]
    assert "not-an-ip" not in caplog.text  # never echoed
    assert identity.trusted_proxies("") == ()


def test_without_trusted_proxies_the_socket_peer_is_the_key_and_the_header_is_ignored():
    h = {"x-forwarded-for": "203.0.113.9"}
    assert identity.limit_key(h, "10.0.0.5", ()) == "addr:10.0.0.5"
    assert identity.limit_key(h, "198.51.100.1", TRUSTED) == "addr:198.51.100.1"  # an untrusted peer picks no key


def test_a_trusted_peer_is_keyed_by_the_rightmost_untrusted_forwarded_address():
    h = {"X-Forwarded-For": "1.2.3.4, 203.0.113.9, 10.0.1.7"}
    assert identity.limit_key(h, "10.0.0.5", TRUSTED) == "addr:203.0.113.9"  # 1.2.3.4 is client-supplied
    assert identity.limit_key({"x-forwarded-for": "[2001:db8::1]"}, "::1", TRUSTED) == "addr:2001:db8::1"
    assert identity.limit_key({"x-forwarded-for": "203.0.113.9:5678"}, "10.0.0.5", TRUSTED) == "addr:203.0.113.9"
    assert identity.limit_key({"x-forwarded-for": "[2001:db8::1]:443"}, "::1", TRUSTED) == "addr:2001:db8::1"
    assert identity.limit_key({"x-forwarded-for": "2001:db8::2"}, "::1", TRUSTED) == "addr:2001:db8::2"


def test_a_trusted_peer_without_a_forwarded_address_is_keyed_per_credential():
    a = identity.limit_key({"x-api-key": "ccwt_a"}, "10.0.0.5", TRUSTED)
    b = identity.limit_key({"x-api-key": "ccwt_b"}, "10.0.0.5", TRUSTED)
    assert a.startswith("cred:") and b.startswith("cred:") and a != b and "ccwt_" not in a
    assert identity.limit_key({"x-forwarded-for": "garbage"}, "10.0.0.5", TRUSTED).startswith("cred:")
    assert identity.limit_key({"x-forwarded-for": "10.0.1.9"}, "10.0.0.5", TRUSTED).startswith("cred:")  # all trusted


class _Book:
    """A window book whose view reports `others` failures from the other replicas on top of this replica's."""

    def __init__(self, others=0, fail=False):
        self.others, self.fail, self.hits = others, fail, {}

    def hit(self, scope, key, limit, now):
        if self.fail:
            raise ValueError("refused")
        self.hits[(scope, key)] = self.hits.get((scope, key), 0) + 1

    def view(self, scope, key, limit, now):
        if self.fail:
            raise ValueError("refused")
        return json.dumps({"count": self.others + self.hits.get((scope, key), 0), "limit": limit})


def test_the_shared_limiter_blocks_on_the_failures_of_every_replica():
    book = _Book(others=15)
    lim = identity.SharedFailureLimiter(book=book)
    for _ in range(5):
        lim.fail("addr:1.2.3.4", 100)
    assert not lim.blocked("addr:1.2.3.4", 100)  # 20 over all replicas: not more than 20
    lim.fail("addr:1.2.3.4", 100)
    assert lim.blocked("addr:1.2.3.4", 100)  # the 21st, while this replica alone counted 6
    assert not lim.blocked("addr:5.6.7.8", 100)
    assert all(scope == identity.AUTH_FAIL_SCOPE and "1.2.3.4" not in key for scope, key in book.hits)


def test_the_shared_limiter_fails_closed_and_keeps_its_local_count():
    lim = identity.SharedFailureLimiter(book=_Book(fail=True))
    lim.fail("k", 100)  # the book refusing a hit never raises
    assert lim.blocked("k", 100)
    local = identity.SharedFailureLimiter()
    for _ in range(21):
        local.fail("k", 100)
    assert local.blocked("k", 100) and not local.blocked("j", 100)  # no book: the replica alone, as before


def test_the_shared_limiter_over_a_real_book_in_local_mode():
    lim = identity.SharedFailureLimiter(local=catalog.FailureLimiter(1000), book=scale.window_book())
    for _ in range(20):
        lim.fail("k", 100)
    assert not lim.blocked("k", 100)
    lim.fail("k", 100)
    assert lim.blocked("k", 100)


def _resolver(monkeypatch, trusted):
    r = identity.WorkspaceTokenResolver(None, mode="shared", listen=False, last_used=False, trusted=trusted)
    monkeypatch.setattr(r, "_lookup", lambda token_id, now: None)  # an unknown token: invalid_credential
    return r


def test_a_balancer_never_blocks_everyone_behind_it(monkeypatch):
    r = _resolver(monkeypatch, "127.0.0.1")
    bad = {"x-api-key": "ccwt_" + "a" * 40, "x-forwarded-for": "203.0.113.9"}
    for _ in range(21):
        r.resolve(bad, "127.0.0.1")
    assert r.resolve(bad, "127.0.0.1").status == 429  # that client is blocked
    other = {"x-api-key": "ccwt_" + "b" * 40, "x-forwarded-for": "203.0.113.10"}
    assert r.resolve(other, "127.0.0.1").status == 401  # another client behind the same balancer is not
    no_xff = {"x-api-key": "ccwt_" + "c" * 40}
    assert r.resolve(no_xff, "127.0.0.1").status == 401


def test_without_trusted_proxies_the_peer_is_limited_whatever_it_forwards(monkeypatch):
    r = _resolver(monkeypatch, "")
    for n in range(21):
        r.resolve({"x-api-key": "ccwt_" + "a" * 40, "x-forwarded-for": f"203.0.113.{n}"}, "198.51.100.1")
    assert r.resolve({"x-api-key": "ccwt_" + "a" * 40, "x-forwarded-for": "203.0.113.99"},
                     "198.51.100.1").status == 429


def test_set_failure_book_shares_the_resolver_limiter():
    r = identity.WorkspaceTokenResolver(None, mode="shared", listen=False, last_used=False)
    book = scale.window_book()
    r.set_failure_book(book)
    assert r._limiter.book is book


def test_the_proxy_shares_auth_failures_in_a_book_of_their_own():
    src = (ps.DEMO / "cc_proxy.py").read_text(encoding="utf-8")
    assert "r.set_failure_book(auth_book)" in src and "r.set_failure_book(windows)" not in src
    assert 'name="auth_failures")]' in src


@pytest.mark.parametrize("peer", ["", None, 12])
def test_an_odd_peer_is_still_a_key(peer):
    assert identity.limit_key({}, peer, TRUSTED) == "addr:"
