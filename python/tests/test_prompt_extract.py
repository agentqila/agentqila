import json

from context_compiler._core import prompt_extract, prompt_version


def test_extract_round_trip_from_python():
    body = json.dumps({
        "system": "sys",
        "messages": [{"role": "user", "content": "<system-reminder>Contents of CLAUDE.md</system-reminder>hello"}],
    }).encode()
    p = json.loads(prompt_extract(body))
    assert p["system"]["text"] == "sys"
    assert p["domain"]["text"] == "Contents of CLAUDE.md"
    assert p["user"]["text"] == "hello"
    assert p["human_turn"] is True


def test_version_matches_extract_hash():
    assert json.loads(prompt_version("system", "sys"))["hash"] == json.loads(
        prompt_extract(json.dumps({"system": "sys", "messages": []}).encode()))["system"]["hash"]
