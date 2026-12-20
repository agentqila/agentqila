"""Run the leakage paths under each profile in a fresh sandbox, scan every durable destination, compare with the
expectation matrix and write the report (markdown + JSON). Report-only by default; `gate=True` returns non-zero on
any LEAK."""
from __future__ import annotations

import dataclasses
import json
import os
import secrets
import tempfile
import time
import types
from pathlib import Path

from .. import harness
from ..config import SandboxConfig, check_dsn
from . import matrix, scan
from .canary import CanarySet, redact
from .paths import PATHS, TIMEOUTS

PROFILES = ("baseline", "metadata_only", "redacted", "encrypted")

#: Where content-derived text is written (file, anchor text): resolved to file:line on the tree under test.
WRITERS = {
    "cc_guard_events.message": ("python/context_compiler/metrics/postgres.py",
                                '"message": redact_secrets(str(row.get("message") or ""))[:1000]',
                                "PostgresSink.emit_guard_event: redact_secrets(message)[:1000], mode-blind"),
    "cc_guardrail_events.detail": ("python/context_compiler/metrics/postgres.py",
                                   '"detail": (redact_secrets(str(event["detail"]))[:1000]',
                                   "PostgresSink.emit_guardrail_event: redact_secrets(detail)[:1000], mode-blind"),
    "cc_rule_firings.matched": ("python/context_compiler/rule_actions.py", "FIRING_INSERT_SQL = ",
                                "rule_actions FIRING_INSERT_SQL: matched jsonb as given"),
    "cc_breakpoint_events.trigger_detail": ("python/context_compiler/metrics/postgres.py",
                                            '"trigger_detail": _json.dumps(detail)',
                                            "PostgresSink.emit_breakpoint_event"),
    "outbox_quarantine": ("python/context_compiler/metrics/postgres.py",
                          'row["message"] = redact_secrets(str(row.get("message") or ""))[:200]',
                          "_minimal_decision_row: guard message redact_secrets(...)[:200], mode-blind"),
    "proxy_stderr": ("proxy/cc_proxy.py", 'logger.warning("proxy_error %s %s %s"',
                     "proxy_error rid kind repr(exc)"),
    "cc_audit.detail": ("python/context_compiler/dashboard/server.py", "async def _audit_write(",
                        "dashboard _audit_write (detail as given)"),
    "webhooks": ("python/context_compiler/breakpoints.py", "def _send_webhook(", "BreakpointManager._send_webhook"),
    "otel": ("python/context_compiler/otel_export.py", "def ", "otel_export (span attributes)"),
    "debug_log": ("proxy/cc_proxy.py", "DEBUG_LOG_PATH = _debug_log_path", "the debug log handler"),
    "cc_runs.title": ("python/context_compiler/runs.py", "title = privacy_mode.protect_label(title, mode)",
                      "runs: protect_label(title) (Standard: redact_secrets + PII patterns)"),
    "cc_spans.metadata": ("python/context_compiler/interceptor.py",
                          'meta["prompt"] = privacy_mode.protect_label(str(prompt_preview)[:200])',
                          "interceptor: prompt preview protect_label(prompt[:200])"),
    "cc_cbe_evaluations.breakdown": ("python/context_compiler/metrics/postgres.py",
                                     '"breakdown": _json.dumps(evaluation.get("breakdown", {}))',
                                     "PostgresSink.emit_cbe_evaluation: the CBE breakdown JSON as given, mode-blind"),
    "cc_quality_goldens.prompt_text": ("python/context_compiler/quality_ab.py", "INSERT INTO cc_quality_goldens",
                                       "quality_ab.PgStore.add_golden: prompt_text, reference, check_def in clear"),
    "cc_quality_goldens.reference": ("python/context_compiler/quality_ab.py", "INSERT INTO cc_quality_goldens",
                                     "quality_ab.PgStore.add_golden"),
    "cc_quality_goldens.check_def": ("python/context_compiler/quality_ab.py", "INSERT INTO cc_quality_goldens",
                                     "quality_ab.PgStore.add_golden"),
    "cc_quality_results.answer": ("python/context_compiler/quality_ab.py", "INSERT INTO cc_quality_results",
                                  "quality_ab.PgStore result insert: model answer in clear"),
}


def rerender(json_path: Path, worktree: Path) -> Path:
    """Re-attach writer locations and rewrite the markdown from an existing leakage-report.json (no rerun)."""
    exp = matrix.load()
    rep = json.loads(Path(json_path).read_text("utf-8"))
    for res in rep["profiles"].values():
        for f in res.get("findings", []):
            f["writer"] = writer_for(worktree, f)
    rep["leaks"] = prioritised_leaks(rep, exp)
    md, _js = write_report(rep, Path(json_path).parent)
    return md


def _line_of(worktree: Path, rel: str, anchor: str):
    try:
        for i, line in enumerate((Path(worktree) / rel).read_text("utf-8", "replace").splitlines(), 1):
            if anchor in line:
                return f"{rel}:{i}"
    except OSError:
        pass
    return rel


def writer_for(worktree: Path, f: dict):
    keys = [f["where"]] if f["kind"] == "db" else []
    keys += [f["dest"]]
    for k in keys:
        if k in WRITERS:
            rel, anchor, label = WRITERS[k]
            return {"location": _line_of(worktree, rel, anchor), "what": label}
    return None


class LeakRun:
    """What a path sees besides ctx: its canaries, dashboard calls, outbox snapshots, notes and captured text."""

    def __init__(self, sb, canaries: CanarySet, profile: str, settings: dict, outbox_dir: Path):
        self.sb, self.cs, self.profile, self.profile_settings = sb, canaries, profile, settings
        self.outbox_dir = outbox_dir
        self.snapshots: list = []
        self.payloads: list = []  # (receiver, where, bytes)
        self.notes: dict = {}

    def canaries(self, path: str) -> dict:
        return self.cs.for_path(path)

    def note(self, path, key, value):
        self.notes.setdefault(path, {})[key] = value

    def _dash(self, method, route, body=None):
        return harness.http(method, self.sb.cfg.dashboard_url + route, body,
                            headers={"authorization": f"Bearer {self.sb.dash_token}"}, timeout=60)

    def dash_call(self, method, route, body=None):
        st, _h, raw = self._dash(method, route, body)
        try:
            return st, json.loads(raw)
        except Exception:
            return st, raw.decode("utf-8", "replace")[:300]

    def dash_raw(self, method, route):
        st, _h, raw = self._dash(method, route)
        return st, raw

    def outbox_files(self) -> list:
        if not self.outbox_dir.exists():
            return []
        return [p for p in self.outbox_dir.rglob("*") if p.is_file() and p.suffix != ".lock" and p.name != "lock"]

    def snapshot_outbox(self, path: str):
        found, files = scan.scan_tree(self.outbox_dir, self.sb_matcher)
        rel = self.outbox_dir.relative_to(self.sb.cfg.work_dir).as_posix()
        for f in found:
            f.where = f"{rel}/{f.where} (snapshot while the DB was down)"
        self.snapshots += found
        self.note(path, "outbox_files_snapshotted", len(files))

    def capture_payload(self, receiver, where, raw):
        self.payloads.append((receiver, where, raw or b""))

    def capture_text(self, name, text):
        self.payloads.append(("process", name, (text or "").encode("utf-8", "replace")))


def profile_env(cfg: SandboxConfig, settings: dict) -> dict:
    w = cfg.work_dir
    cc = w / "home" / ".context-compiler"
    env = {
        "CC_PRIVACY_MODE": settings["privacy_mode"],
        "CC_PROXY_DEBUG_LOG": str(w / "cc_proxy_debug.leak.log"),
        "CC_OUTBOX_DIR": str(cc / "outbox" / "leak"),
        "CC_CHECKPOINT_DIR": str(cc / "checkpoint"),
        "CC_PROXY_DEBUG_CHECKPOINT_DIR": str(cc / "debug-checkpoints"),
        "CC_PROXY_CAPTURE_DECISIONS": "1",
        "CC_PROXY_CAPTURE_PATH": str(cc / "decision-samples.jsonl"),
        "CC_OTEL_ENABLED": "true",
        "CC_OTEL_ENDPOINT": f"{cfg.upstream_url}/fake-otlp",
        "CC_PROXY_DEBUG": "1",
        "CC_PROXY_DEBUG_TIMEOUT_S": "4",
        "CC_PROXY_DEBUG_ON_TIMEOUT": "reject",
        "CC_BREAKPOINT_PAUSE_S": "2",
        "CC_ANOMALY_WEBHOOK_URL": f"{cfg.upstream_url}/fake-webhook/anomaly",
    }
    if settings["privacy_mode"] == "encrypted":
        env["CC_ENCRYPTION_KEY"] = secrets.token_hex(32)  # per run, never written anywhere else
    return env


def _finding_dict(f: scan.Found) -> dict:
    d = f.safe()
    d["dest"] = matrix.classify(f.kind, f.where)
    return d


def run_profile(profile: str, settings: dict, base_cfg: dict, only_paths=None, log=print) -> dict:
    cs = CanarySet()
    cfg = SandboxConfig(store_content=bool(settings["store_content"]), **base_cfg)
    cfg.extra_env = profile_env(cfg, settings)
    tmp = Path(tempfile.gettempdir())
    before = scan.temp_snapshot(tmp)
    out = {"profile": profile, "settings": {k: settings[k] for k in ("privacy_mode", "store_content")},
           "paths": {}, "findings": [], "scanned": {}, "errors": []}
    t0 = time.time()
    with harness.Sandbox(cfg, log=log) as sb:
        lk = LeakRun(sb, cs, profile, settings, Path(cfg.extra_env["CC_OUTBOX_DIR"]))
        lk.sb_matcher = None
        status0 = sb.capabilities()
        out["proxy_status_sections"] = sorted(status0)
        for name, fn in PATHS:
            if only_paths and name not in only_paths:
                continue
            cs.for_path(name)  # canaries exist before the path runs (snapshots need the matcher)
            lk.sb_matcher = cs.matcher()
            mod = types.SimpleNamespace(NAME=f"leak:{name}", run=(lambda ctx, _fn=fn: _fn(ctx, lk)),
                                        TIMEOUT_S=TIMEOUTS.get(name, 180))
            log(f"[leak] {profile} :: {name}")
            res = sb.run(mod)
            v = res.verdict
            status = {"PASS": "RAN", "FAIL": "RAN_UNCONFIRMED", "SKIP": "SKIPPED"}.get(v, v)
            skips = [c for c in res if c.status == "skip"]
            out["paths"][name] = {
                "status": status,
                "declared": matrix.load().get("skipped_paths", {}).get(name) if status == "SKIPPED" else None,
                "checks": [{"name": c.name, "status": c.status, "detail": _scrub(c.detail, cs)} for c in res],
                "reason": _scrub(skips[0].detail, cs) if status == "SKIPPED" and skips else None,
                "notes": lk.notes.get(name, {}),
            }
            log(f"[leak]   -> {status}")
        try:  # what the proxy reports about its sinks
            st = harness.http("GET", cfg.proxy_url + "/__cc_status", timeout=10)
            body = json.loads(st[2]) if st[0] == 200 else {}
            out["otel_status"] = body.get("otel")
            out["recording_status"] = {k: body.get("recording", {}).get(k) for k in ("outbox", "state")} \
                if isinstance(body.get("recording"), dict) else body.get("recording")
        except Exception as e:
            out["errors"].append(f"status: {type(e).__name__}")
        time.sleep(6)  # background writers flush (1 s), OTel batch export
        sb.proxy.stop()  # graceful: final flushes (trace writer drain, OTel shutdown) before the scan
        sb.dashboard.stop()
        m = cs.matcher()
        # (1) database: every text-like column of every table
        import psycopg
        check_dsn(cfg.dsn, cfg)
        with psycopg.connect(cfg.dsn, connect_timeout=10) as conn:
            db_found, tables = scan.scan_db(conn, m)
        out["db_tables"] = {t: c for t, c in tables.items()}
        out["db_rows"] = {t: n for t, n in getattr(scan.scan_db, "row_counts", {}).items() if n}
        out["findings"] += [_finding_dict(f) for f in db_found]
        # (2) files: the whole run dir (HOME: outbox, quarantine, checkpoints, debug-checkpoints, decision samples;
        # the debug log; proxy and dashboard stdout/stderr)
        file_found, files = scan.scan_tree(cfg.work_dir, m)
        out["files"] = files
        out["findings"] += [_finding_dict(f) for f in file_found]
        out["findings"] += [_finding_dict(f) for f in lk.snapshots]
        # (3) captured outbound payloads: fake OTLP collector, fake webhook receiver; export responses; process logs
        caps = sb.fake.captures()
        out["captures"] = {"otlp": sum(c["receiver"] == "otlp" for c in caps),
                           "webhook": sum(c["receiver"] == "webhook" for c in caps)}
        for c in caps:
            out["findings"] += [_finding_dict(f) for f in scan.scan_bytes(
                m, c["raw"], "payload", f"{c['receiver']}:{c['path']}")]
            out["findings"] += [_finding_dict(f) for f in scan.scan_bytes(
                m, json.dumps(c["headers"]), "payload", f"{c['receiver']}:{c['path']} (headers)")]
        for receiver, where, raw in lk.payloads:
            out["findings"] += [_finding_dict(f) for f in scan.scan_bytes(m, raw, "payload", f"{receiver}:{where}")]
        out["exports_called"] = [w for r, w, _ in lk.payloads if r == "export"]
        # (4) temp dir diff (outside our run dir)
        after = scan.temp_snapshot(tmp)
        tf, tfiles = scan.scan_temp_diff(before, after, m, str(cfg.work_dir))
        out["temp_files_scanned"] = len(tfiles)
        out["findings"] += [_finding_dict(f) for f in tf]
        out["scanned"] = _scanned(out, cfg)
        out["canaries"] = [c.safe() for c in cs.canaries]
    out["elapsed_s"] = round(time.time() - t0, 1)
    for f in out["findings"]:
        f["writer"] = writer_for(base_cfg.get("worktree") or cfg.worktree, f)
    return out


def _scrub(text, cs: CanarySet):
    s = str(text or "")
    for c in cs.canaries:
        s = s.replace(c.value, redact(c.value))
    return s


def _scanned(out: dict, cfg: SandboxConfig) -> dict:
    """destination class -> True (scanned) or the reason it was not."""
    exp = matrix.load()
    sc = {}
    tables = out.get("db_tables", {})
    for row in exp["rows"]:
        sc[row] = "no table of this class in the schema"
    for t, cols in tables.items():
        for c in cols:
            sc[matrix.classify("db", f"{t}.{c}")] = True
    for row in ("proxy_stderr", "dashboard_log", "outbox_quarantine", "checkpoint", "debug_log",
                "tool_decisions_file", "temp_files"):
        sc[row] = True  # the whole run dir and the temp diff are walked; an absent file is "nothing stored"
    caps = out.get("captures", {})
    otel = out.get("otel_status")
    sc["otel"] = True if caps.get("otlp") else (
        f"the fake OTLP collector received nothing (proxy /__cc_status.otel: {json.dumps(otel)[:200]})")
    sc["webhooks"] = True if caps.get("webhook") else "the fake webhook receiver received nothing"
    sc["csv_export"] = True if out.get("exports_called") else "no export route answered"
    sc["backups"] = exp["rows"]["backups"].get("not_scanned", "not scanned")
    return sc


def run_all(profiles, base_cfg, only_paths=None, log=print) -> dict:
    exp = matrix.load()
    report = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "worktree": str(base_cfg.get("worktree")),
              "profiles": {}, "skipped_profiles": {}}
    for name, spec in exp["profiles"].items():
        if spec.get("runnable") is False:
            report["skipped_profiles"][name] = spec.get("plan")
    for p in profiles:
        settings = exp["profiles"][p]
        try:
            res = run_profile(p, settings, base_cfg, only_paths, log)
        except Exception as e:  # a profile that could not start is reported, never PASS
            report["profiles"][p] = {"profile": p, "error": f"{type(e).__name__}: {str(e)[:400]}", "cells": [],
                                     "paths": {}, "findings": []}
            continue
        res["cells"] = matrix.compare(exp, p, res["findings"], res["scanned"])
        res["summary"] = matrix.summary(res["cells"])
        res["summary"]["SKIPPED_PATHS"] = sum(1 for v in res["paths"].values() if v["status"] == "SKIPPED")
        res["summary"]["UNCONFIRMED_PATHS"] = sum(1 for v in res["paths"].values() if v["status"] == "RAN_UNCONFIRMED")
        report["profiles"][p] = res
    report["leaks"] = prioritised_leaks(report, exp)
    return report


def prioritised_leaks(report: dict, exp: dict) -> list:
    """One entry per (profile, location, class) that makes a cell LEAK, P1 first:
    P1 a SECRET / PII canary; P2 content under Metadata only or Encrypted; P3 the rest."""
    out = []
    for p, res in report["profiles"].items():
        cells = {c["row"]: c for c in res.get("cells", [])}
        groups = {}
        for f in res.get("findings", []):
            c = cells.get(f["dest"])
            if not c or c["status"] != "LEAK" or not matrix.leaking_hits(c["cell"], [f]):
                continue
            k = (f["where"].split(" (")[0], f["cls"])
            g = groups.setdefault(k, {"profile": p, "dest": f["dest"], "plan_row": exp["rows"][f["dest"]]["plan_row"],
                                      "cell": c["cell"], "where": k[0], "cls": f["cls"], "paths": set(),
                                      "variants": set(), "rows": set(), "writer": f.get("writer")})
            g["paths"].add(f["path"])
            g["variants"].add(f["variant"])
            if f.get("row_id"):
                g["rows"].add(str(f["row_id"])[:40])
        for g in groups.values():
            pr = 1 if g["cls"] in ("SECRET", "PII") else (2 if p in ("metadata_only", "encrypted") else 3)
            out.append({**g, "priority": f"P{pr}", "paths": sorted(g["paths"]), "variants": sorted(g["variants"]),
                        "rows": sorted(g["rows"])[:5]})
    out.sort(key=lambda g: (g["priority"], PROFILES.index(g["profile"]) if g["profile"] in PROFILES else 9,
                            g["where"], g["cls"]))
    return out


# ── report ──
def write_report(report: dict, out_dir: Path) -> tuple:
    out_dir.mkdir(parents=True, exist_ok=True)
    js = out_dir / "leakage-report.json"
    md = out_dir / "leakage-report.md"
    slim = json.loads(json.dumps(report, default=str))
    js.write_text(json.dumps(slim, indent=1, sort_keys=False), "utf-8")
    md.write_text(render_md(slim), "utf-8")
    return md, js


def render_md(r: dict) -> str:
    exp = matrix.load()
    profs = [p for p in PROFILES if p in r["profiles"]]
    L = ["# Leakage report (content protection)", "",
         f"Generated {r['generated_at']} against `{r['worktree']}` by `python -m scripts.sandbox_e2e.leakage`. "
         "Report-only (exit 0); `--gate` exits non-zero on any LEAK, any RAN_UNCONFIRMED path and any UNEXPECTED_ABSENCE in a Standard column (baseline, redacted). Canaries are shown by their first 4 characters "
         "only.", "",
         "Cell key: PASS (nothing forbidden found), LEAK (a canary where the matrix says never / ids_only / "
         "encrypted, or a SECRET/PII canary where it says redacted), UNEXPECTED_ABSENCE (nothing stored where "
         "content is allowed; a gate failure in the Standard columns), UNPROVEN (an absence expectations.json lists with a reason: the path is not proven to store anything there), UNVERIFIED (the run could not scan that destination).", ""]
    L += ["## Summary per profile", "", "| Profile | Settings | PASS | LEAK | UNEXPECTED_ABSENCE | UNPROVEN | UNVERIFIED | "
          "paths SKIPPED | paths RAN_UNCONFIRMED |", "|---|---|---|---|---|---|---|---|---|"]
    for p in profs:
        res = r["profiles"][p]
        if res.get("error"):
            L.append(f"| {p} | - | - | - | - | - | - | error: {res['error']} |")
            continue
        s = res["summary"]
        st = res["settings"]
        L.append(f"| {p} | mode={st['privacy_mode']}, store_content={int(bool(st['store_content']))} | {s['PASS']} | "
                 f"{s['LEAK']} | {s['UNEXPECTED_ABSENCE']} | {s.get('UNPROVEN', 0)} | {s['UNVERIFIED']} | {s['SKIPPED_PATHS']} | "
                 f"{s['UNCONFIRMED_PATHS']} |")
    for p, why in r.get("skipped_profiles", {}).items():
        L.append(f"| {p} | SKIPPED: {why} | | | | | | |")
    L += ["", "## Matrix: destination class x profile", "",
          "Each cell: expected / status (canary hits; leaking hits).", "",
          "| Destination | Plan row | " + " | ".join(profs) + " |", "|---|---|" + "---|" * len(profs)]
    for row, spec in exp["rows"].items():
        cells = []
        for p in profs:
            c = next((c for c in r["profiles"][p].get("cells", []) if c["row"] == row), None)
            cells.append("-" if c is None else f"{c['cell']} / **{c['status']}** ({c['count']}; {c['leaking']})")
        L.append(f"| {row} | {spec['plan_row']} | " + " | ".join(cells) + " |")
    L += ["", "## Rows present per destination (positive control: the sink was written)", "",
          "| Profile | destination: tables (rows) |", "|---|---|"]
    for p in profs:
        per = {}
        for t, n in r["profiles"][p].get("db_rows", {}).items():
            per.setdefault(matrix.classify("db", t + ".?"), []).append(f"{t} ({n})")
        L.append(f"| {p} | " + "; ".join(f"**{k}**: {', '.join(v)}" for k, v in sorted(per.items())) + " |")
    L += ["", "## Hits per path (profile x destination x path)", ""]
    for p in profs:
        res = r["profiles"][p]
        rows = [(c["row"], c["by_path"]) for c in res.get("cells", []) if c["by_path"]]
        L += [f"### {p}", ""]
        if not rows:
            L += ["No canary hits.", ""]
            continue
        L += ["| Destination | path: hits |", "|---|---|"]
        for row, bp in rows:
            L.append(f"| {row} | " + ", ".join(f"{k}: {v}" for k, v in sorted(bp.items())) + " |")
        L.append("")
    L += ["## Paths", "", "| Path | " + " | ".join(profs) + " |", "|---|" + "---|" * len(profs)]
    names = []
    for p in profs:
        for n in r["profiles"][p].get("paths", {}):
            if n not in names:
                names.append(n)
    for n in names:
        cells = []
        for p in profs:
            v = r["profiles"][p].get("paths", {}).get(n)
            cells.append("-" if not v else v["status"])
        L.append(f"| {n} | " + " | ".join(cells) + " |")
    L += ["", "Skip reasons and unconfirmed triggers:", ""]
    seen = set()
    for p in profs:
        for n, v in r["profiles"][p].get("paths", {}).items():
            if v["status"] == "SKIPPED" and (n, v["reason"]) not in seen:
                seen.add((n, v["reason"]))
                L.append(f"- `{n}` SKIPPED: {v['reason']}")
            for c in v["checks"]:
                if c["status"] == "fail":
                    L.append(f"- `{n}` ({p}) unconfirmed: {c['name']}: {c['detail'][:300]}")
                elif c["status"] == "skip" and v["status"] != "SKIPPED" and (n, c["name"]) not in seen:
                    seen.add((n, c["name"]))
                    L.append(f"- `{n}` partial skip: {c['name']}: {c['detail'][:300]}")
    L += ["", "## Unverified destinations", ""]
    for p in profs:
        for c in r["profiles"][p].get("cells", []):
            if c["status"] == "UNVERIFIED":
                L.append(f"- {p} / `{c['row']}`: {c['reason']}")
    L += ["", "## Unproven (absences listed in expectations.json, with the reason)", ""]
    for p in profs:
        for c in r["profiles"][p].get("cells", []):
            if c["status"] == "UNPROVEN":
                L.append(f"- {p} / `{c['row']}`: {c['reason']}")
    L += ["", "## Gate", ""]
    L += [f"- {f}" for f in matrix.gate_failures(r)] or ["- nothing: `--gate` exits 0"]
    L += ["", "## LEAKS (prioritised)", "",
          "P1 = a SECRET or PII canary; P2 = content under Metadata only or Encrypted; P3 = other forbidden content.",
          "", "| Pri | Profile | Destination (plan row) | Location | Class | Paths | Variants | Rows | Written by |",
          "|---|---|---|---|---|---|---|---|---|"]
    for g in r.get("leaks", []):
        w = g.get("writer") or {}
        L.append(f"| {g['priority']} | {g['profile']} | {g['dest']} ({g['plan_row']}) | `{g['where']}` | {g['cls']} | "
                 f"{', '.join(g['paths'])} | {', '.join(g['variants'])} | {', '.join(g['rows'])} | "
                 f"{('`' + w['location'] + '` ' + w['what']) if w else 'not determined'} |")
    if not r.get("leaks"):
        L.append("| - | - | no LEAK | | | | | | |")
    L.append("")
    return "\n".join(L)
