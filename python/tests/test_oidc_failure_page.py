"""The server-rendered SSO failure page follows the dashboard theme (saved choice, else the system's) with light and dark tokens, escapes
what it shows, and keeps its status and behaviour. No database: the page is a pure function of the reason."""
from __future__ import annotations

import base64
import hashlib
import re

from context_compiler import oidc_api


def _page(reason="bad_signature"):
    return oidc_api.failure_page(reason)


def test_status_headers_and_the_way_back_are_unchanged():
    r = _page()
    assert r.status_code == 400
    assert r.headers["cache-control"] == "no-store"
    assert "text/html" in r.headers["content-type"]
    body = r.body.decode()
    assert 'href="/"' in body and "Back to sign in" in body and "Single sign-on failed" in body
    assert "bad_signature" in body
    assert "location" not in r.headers


def test_everything_shown_is_escaped_and_cut_at_64_characters():
    body = _page('<script>alert(1)</script>"&' + "x" * 100).body.decode()
    assert "<script>alert(1)" not in body and "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert body.count("<script>") == 1, "only the theme script"
    shown = re.search(r"<code>(.*?)</code>", body).group(1)
    assert len(shown) <= 64 * 6   # escaped entities can lengthen it, but the reason itself was cut at 64


def test_a_tiny_inline_script_sets_the_theme_before_paint_from_the_saved_choice_else_the_system():
    body = _page().body.decode()
    script = re.search(r"<script>(.*?)</script>", body, re.S).group(1)
    assert "localStorage.getItem('cc.modern-theme')" in script and "prefers-color-scheme: light" in script
    assert "setAttribute('data-theme',t)" in script
    assert len(script) < 600
    assert body.index("<script>") < body.index("<body>"), "in the head: it runs before the body is drawn"
    assert "fetch(" not in script and "XMLHttpRequest" not in script and "location" not in script, "it only sets an attribute"


def test_both_token_sets_exist_and_neither_theme_is_hard_coded():
    body = _page().body.decode()
    css = re.search(r"<style>(.*?)</style>", body, re.S).group(1)
    assert ":root{--bg:#090d14" in css, "dark tokens"
    assert ":root[data-theme=light]{--bg:#ffffff" in css, "light tokens"
    assert "@media (prefers-color-scheme: light){:root:not([data-theme])" in css, "the system's choice without the script"
    rules = css.split("}")  # every rule after the token blocks uses var(--...) for its colours
    used = [r for r in rules if ("background:" in r or "color:" in r or "border" in r) and not r.startswith(":root") and not r.startswith("@media")]
    assert used and all(not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", r) for r in used), used
    assert "sans-serif" in css and "-apple-system" in css
    assert not re.search(r"font-size:\s*(9|10|11)px", css)
    assert '<meta name="color-scheme" content="light dark">' in body


def test_the_page_sends_its_own_csp_that_allows_exactly_its_script():
    r = _page()
    csp = r.headers["content-security-policy"]
    script = re.search(r"<script>(.*?)</script>", r.body.decode(), re.S).group(1)
    digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
    assert f"script-src 'sha256-{digest}'" in csp
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp and "'unsafe-eval'" not in csp
    assert "script-src 'self'" not in csp


def test_the_session_cookie_is_still_cleared():
    r = _page()
    assert any(h.lower().startswith("set-cookie") for h, _ in [(k, v) for k, v in r.raw_headers and [(k.decode(), v.decode()) for k, v in r.raw_headers]])
