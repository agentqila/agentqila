"""scripts/backfill_runs.py: the orphan repair pass runs after the normal pass, or alone (no DB)."""
import contextlib
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backfill_runs.py"


@pytest.fixture
def cli(monkeypatch):
    spec = importlib.util.spec_from_file_location("backfill_runs_cli", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    calls = []
    import psycopg
    from context_compiler import runs_backfill
    monkeypatch.setattr(mod, "_dsn", lambda: "fake")  # never the real DB
    monkeypatch.setattr(psycopg, "connect", lambda dsn: contextlib.nullcontext(object()))
    monkeypatch.setattr(runs_backfill, "backfill", lambda conn, apply: calls.append(("backfill", apply)) or {"runs": 1})
    monkeypatch.setattr(runs_backfill, "repair_orphans",
                        lambda conn, apply: calls.append(("repair", apply)) or {"orphans_repaired": 2})
    return mod, calls


def test_default_runs_backfill_then_repair_as_dry_run(cli, capsys):
    mod, calls = cli
    assert mod.main([]) == 0
    assert calls == [("backfill", False), ("repair", False)]
    out = capsys.readouterr().out
    assert '"runs": 1' in out and '"orphans_repaired": 2' in out


def test_repair_orphans_flag_runs_only_the_repair_pass(cli):
    mod, calls = cli
    assert mod.main(["--repair-orphans", "--apply"]) == 0
    assert calls == [("repair", True)]


def test_fill_compression_flag_runs_only_the_fill_pass_dry_by_default(cli, monkeypatch, capsys):
    mod, calls = cli
    from context_compiler import runs_backfill
    monkeypatch.setattr(runs_backfill, "fill_compression",
                        lambda conn, apply: calls.append(("fill", apply)) or {"compression_filled": 3})
    assert mod.main(["--fill-compression"]) == 0
    assert calls == [("fill", False)] and '"compression_filled": 3' in capsys.readouterr().out
    assert mod.main(["--fill-compression", "--apply"]) == 0
    assert calls[-1] == ("fill", True)


def test_link_sessions_flag_runs_only_the_link_pass_dry_by_default(cli, monkeypatch, capsys, tmp_path):
    mod, calls = cli
    from context_compiler import runs_backfill
    monkeypatch.setattr(runs_backfill, "link_sessions",
                        lambda conn, projects_root=None, apply=False: calls.append(("link", apply, projects_root))
                        or {"runs_linked": 4})
    assert mod.main(["--link-sessions"]) == 0
    assert calls == [("link", False, None)] and '"runs_linked": 4' in capsys.readouterr().out
    assert mod.main(["--link-sessions", "--apply", "--projects-root", str(tmp_path)]) == 0
    assert calls[-1] == ("link", True, str(tmp_path))


def test_fill_agent_names_flag_runs_only_that_pass_dry_by_default(cli, monkeypatch, capsys, tmp_path):
    mod, calls = cli
    from context_compiler import runs_backfill
    monkeypatch.setattr(runs_backfill, "fill_agent_names",
                        lambda conn, projects_root=None, apply=False: calls.append(("names", apply, projects_root))
                        or {"names_filled": 5})
    assert mod.main(["--fill-agent-names"]) == 0
    assert calls == [("names", False, None)] and '"names_filled": 5' in capsys.readouterr().out
    assert mod.main(["--fill-agent-names", "--apply", "--projects-root", str(tmp_path)]) == 0
    assert calls[-1] == ("names", True, str(tmp_path))
