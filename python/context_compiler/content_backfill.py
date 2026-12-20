"""Rewrite content rows written before content protection slice 2 under the current privacy mode.

    python -m context_compiler.content_backfill --dsn postgresql://...                  # dry run: mode + counts
    python -m context_compiler.content_backfill --dsn postgresql://... --apply --yes    # rewrite

Never run automatically. These rows carry no workspace, so the mode applied is the STRICTEST mode in force anywhere
in the installation, install-wide: one Sealed workspace seals every workspace's rows. Sealed (and Standard
redaction) is IRREVERSIBLE: the original text is gone. Read the dry run's mode and counts before adding --apply --yes.

Safety: refused before any row is touched when the settings cannot be read (no guessed mode) or when the mode is
Encrypted and this process has no CC_ENCRYPTION_KEY (and no org key-service key): the marker never overwrites text.
A row whose new value would be the marker is skipped and counted under `errors`. Idempotent: values already protected
(ciphertext, sealed views, the marker) and values the mode leaves unchanged are skipped, so a second --apply changes
nothing. Covers cc_quality_results.answer, cc_quality_judgements.reason and cc_cbe_evaluations.breakdown.
cc_quality_goldens is append-only by design (a trigger refuses UPDATE / DELETE): workspace goldens still holding
plain text are listed, never changed; retiring them is the owner's deliberate act (drop the table).
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable, Dict

from context_compiler import privacy_mode as pm


class BackfillRefused(RuntimeError):
    """The backfill would not be safe; nothing was written."""


def _mode(connection: Callable) -> str:
    try:
        with connection() as c:
            floor, overrides = pm.read_settings(c)
    except Exception as e:
        raise BackfillRefused(f"privacy settings unreadable ({type(e).__name__}): refusing to guess a mode") from e
    return pm.effective(floor, overrides, None)


def _has_key() -> bool:
    if pm.encryption_key() is not None:
        return True
    try:
        return pm._envelope(None) is not None  # an org key-service key
    except Exception:
        return False


def rewrite(connection: Callable, *, apply: bool = False, mode: str | None = None) -> Dict[str, Any]:
    """Count (and with `apply`, rewrite) the rows that are not protected under `mode` (default: the strictest in
    force). `connection()` is a context manager yielding a psycopg-like connection."""
    mode = mode or _mode(connection)
    if mode == "encrypted" and not _has_key():
        raise BackfillRefused("Encrypted mode but CC_ENCRYPTION_KEY is not set in this process: nothing rewritten")
    keys = ("cc_quality_results.answer", "cc_quality_judgements.reason", "cc_cbe_evaluations.breakdown")
    changed, errors = dict.fromkeys(keys, 0), dict.fromkeys(keys, 0)
    with connection() as c:
        for (sel, upd, key, col) in (
            ("SELECT run_id, task_id, level, sample, answer FROM cc_quality_results WHERE answer IS NOT NULL",
             "UPDATE cc_quality_results SET answer = %s WHERE run_id = %s AND task_id = %s AND level = %s AND sample = %s",
             keys[0], "quality.answer"),
            ("SELECT run_id, task_id, level, sample, reason FROM cc_quality_judgements WHERE reason IS NOT NULL",
             "UPDATE cc_quality_judgements SET reason = %s WHERE run_id = %s AND task_id = %s AND level = %s AND sample = %s",
             keys[1], "quality.reason"),
        ):
            for *k, v in c.execute(sel).fetchall():
                new = pm.protect_stored(v, mode, column=col)
                if new == pm.UNAVAILABLE and v != pm.UNAVAILABLE:
                    errors[key] += 1  # never overwrite text with the marker
                    continue
                if new != v:
                    changed[key] += 1
                    if apply:
                        c.execute(upd, (new, *k))
        for rid, b in c.execute("SELECT id, breakdown FROM cc_cbe_evaluations WHERE breakdown IS NOT NULL").fetchall():
            b = json.loads(b) if isinstance(b, str) else b
            new = pm.protect_tree(b, mode)
            if pm.UNAVAILABLE in json.dumps(new) and pm.UNAVAILABLE not in json.dumps(b):
                errors[keys[2]] += 1
                continue
            if new != b:
                changed[keys[2]] += 1
                if apply:
                    c.execute("UPDATE cc_cbe_evaluations SET breakdown = %s WHERE id = %s", (json.dumps(new), rid))
        goldens = [tid for tid, src, prompt in
                   c.execute("SELECT task_id, source, prompt_text FROM cc_quality_goldens ORDER BY task_id").fetchall()
                   if src != "synthetic" and prompt and not pm.already_protected(prompt)
                   and pm.protect_stored(prompt, mode, column="quality.prompt_text") != prompt]
        if apply:
            c.commit()
    return {"mode": mode, "applied": apply, "would_change": changed, "errors": errors, "goldens_plaintext": goldens}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--apply", action="store_true", help="rewrite (default: dry run, counts only)")
    ap.add_argument("--yes", action="store_true", help="confirm --apply after reading the dry run")
    ap.add_argument("--mode", choices=list(pm.MODES), help="override the mode (default: the strictest in force)")
    a = ap.parse_args(argv)
    import psycopg

    def connection():
        return psycopg.connect(a.dsn, autocommit=False)
    apply = a.apply and a.yes
    try:
        rep = rewrite(connection, apply=apply, mode=a.mode)
    except BackfillRefused as e:
        print(f"REFUSED: {e}")
        return 3
    print(json.dumps(rep, indent=2))
    print(f"mode applied install-wide (the strictest in force): {rep['mode']}. "
          + ("Sealed and Standard redaction are IRREVERSIBLE." if rep["mode"] != "encrypted" else
             "Encrypted rows need the same key to be read back."))
    if a.apply and not a.yes:
        print("dry run only: add --yes to --apply after reading the mode and counts above")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
