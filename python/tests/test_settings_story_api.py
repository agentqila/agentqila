"""GET /api/settings/story: the Rust chapters, each `setting:` ref joined to its live instance-settings item."""
import pytest

pytest.importorskip("fastapi")

from test_instance_settings_api import _client, env  # noqa: E402,F401
from context_compiler import instance_settings as IS  # noqa: E402


def _story(c):
    r = c.get("/api/settings/story")
    assert r.status_code == 200, r.text
    return r.json()["chapters"]


def _setting_items(chapters):
    return [i for ch in chapters for i in ch["items"] if i["ref"].startswith("setting:")]


def test_story_lists_the_seven_chapters_in_order(env):
    ch = _story(_client(env))
    assert len(ch) == 7
    assert all(set(c) == {"id", "title", "intro", "collapsed", "items"} for c in ch)
    assert all(set(i) >= {"ref", "plain", "why", "essential"} for c in ch for i in c["items"])


def test_every_setting_ref_carries_its_live_view_item(env):
    items = _setting_items(_story(_client(env)))
    assert {i["ref"].split(":", 1)[1] for i in items} == set(IS.names())
    for i in items:
        s = i["setting"]
        assert s["name"] == i["ref"].split(":", 1)[1]
        assert {"value", "source", "locked", "applies"} <= set(s)


def test_env_locked_setting_is_marked_locked_in_the_story(env):
    env.setenv("CC_TOKEN_EXPIRY_HOURS", "12")
    items = {i["ref"]: i for i in _setting_items(_story(_client(env)))}
    s = items["setting:CC_TOKEN_EXPIRY_HOURS"]["setting"]
    assert (s["locked"], s["value"], s["source"]) == (True, "12", "env var")


def test_secret_setting_never_exposes_its_value(env):
    env.setenv("CC_ANOMALY_WEBHOOK_URL", "https://hooks.example.com/services/T000/B000/SECRETTOKEN")
    items = {i["ref"]: i for i in _setting_items(_story(_client(env)))}
    s = items["setting:CC_ANOMALY_WEBHOOK_URL"]["setting"]
    assert s["secret"] is True
    assert "SECRETTOKEN" not in str(s)


def test_story_works_without_a_database(env):
    out = IS.story(IS.view(None, {}, {})["items"])
    assert len(out["chapters"]) == 7
    assert all("setting" in i for c in out["chapters"] for i in c["items"] if i["ref"].startswith("setting:"))
    assert all("setting" not in i for c in out["chapters"] for i in c["items"] if not i["ref"].startswith("setting:"))


def test_every_choice_setting_carries_a_plain_label_for_each_option(env):
    items = _setting_items(_story(_client(env)))
    choices = [i for i in items if i["setting"]["kind"] == "choice"]
    assert choices, "the registry has choice settings"
    for i in choices:
        labels = i["option_labels"]
        assert set(labels) == set(i["setting"]["options"]), i["ref"]
        assert all(v.strip() and v not in labels for v in labels.values()), i["ref"]  # a label is words, never the raw value
    enforcement = {i["ref"]: i for i in items}["setting:CC_LOCAL_TOKEN_ENFORCEMENT"]
    assert enforcement["option_labels"]["require_token"] == "Refuse it"
    assert all(i["option_labels"] == {} for i in items if i["setting"]["kind"] != "choice")
