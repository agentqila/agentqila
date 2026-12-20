"""The suite-wide guard (conftest.py): no test reaches the proxy on this machine unless it sets CC_PROXY_URL itself."""
import os


def test_proxy_url_points_at_a_closed_port():
    assert os.environ["CC_PROXY_URL"] == "http://127.0.0.1:9"


def test_a_test_may_set_its_own(monkeypatch):
    monkeypatch.setenv("CC_PROXY_URL", "http://127.0.0.1:12345")
    assert os.environ["CC_PROXY_URL"].endswith(":12345")
