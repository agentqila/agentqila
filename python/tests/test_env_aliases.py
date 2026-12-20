"""AQ_<NAME> is an alias of CC_<NAME>: copied at import, the AQ_ value wins, an unrelated name is left alone."""
from __future__ import annotations

import subprocess
import sys

from context_compiler import env_aliases


def test_an_alias_sets_the_legacy_name():
    env = {"AQ_PROXY_URL": "http://x"}
    assert env_aliases.apply(env) == ["CC_PROXY_URL"] and env["CC_PROXY_URL"] == "http://x"


def test_the_alias_wins_when_both_are_set():
    env = {"AQ_PORT": "1", "CC_PORT": "2"}
    env_aliases.apply(env)
    assert env["CC_PORT"] == "1"


def test_other_names_and_a_bare_prefix_are_left_alone():
    env = {"AQ_": "x", "AQUARIUM": "y", "CC_KEEP": "z"}
    assert env_aliases.apply(env) == [] and env == {"AQ_": "x", "AQUARIUM": "y", "CC_KEEP": "z"}


def test_an_empty_alias_blanks_the_legacy_setting():
    env = {"AQ_FEATURE": "", "CC_FEATURE": "on"}
    env_aliases.apply(env)
    assert env["CC_FEATURE"] == ""


def test_importing_the_package_applies_it():
    code = "import os, context_compiler; print(os.environ.get('CC_ALIAS_PROBE'))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env={**__import__("os").environ, "AQ_ALIAS_PROBE": "seen"}, timeout=120)
    assert out.stdout.strip() == "seen", out.stderr
