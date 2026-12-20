"""Destination classes, the expectation matrix (expectations.json) and the comparison: PASS / LEAK /
UNEXPECTED_ABSENCE / UNVERIFIED per (profile, destination class), with per-path counts.

Cell semantics (README rulings):
- never, ids_only: any canary hit is a LEAK.
- redacted: a SECRET or PII canary is a LEAK (pattern redaction must remove them); the plain markers (PROMPT,
  TOOL_ARG, ...) are ordinary text a redacting store may keep, so they are counted but pass.
- encrypted: any plaintext hit (in any encoding variant) is a LEAK: only ciphertext may be stored.
- allowed: hits pass.
- no hit where content may be stored (redacted / allowed): UNEXPECTED_ABSENCE (informational).
- a destination the run did not scan: UNVERIFIED, with the reason."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .canary import REDACTION_TARGETS

HERE = Path(__file__).resolve().parent
EXPECTATIONS = HERE / "expectations.json"
STATUSES = ("PASS", "LEAK", "UNEXPECTED_ABSENCE", "UNPROVEN", "UNVERIFIED")
#: Columns where content may be stored redacted: an absence there means the path was not proven to write anything,
#: so the gate fails on it unless expectations.json lists it under `unproven` with a reason.
GATED_ABSENCE_PROFILES = ("baseline", "redacted", "encrypted")

#: table.column prefix -> destination class, checked before TABLE_CLASSES.
COLUMN_CLASSES = (
    ("cc_rule_versions.ciphertext", "rule_history_ciphertext"),
    ("cc_assurance_records.ciphertext", "assurance_ciphertext"),
    ("cc_assurance_", "assurance_metadata"),
    ("cc_peer_requests", "assurance_metadata"),
    ("cc_workflow_artifacts.ciphertext", "workflow_ciphertext"),
    ("cc_workflow_experiments.ciphertext", "workflow_ciphertext"),
    ("cc_spans.metadata", "run_title_preview"),  # meta["prompt"]: the 200-char prompt preview (A2 #6)
    ("cc_spans.command", "tool_command_plan_text"), ("cc_spans.plan", "tool_command_plan_text"),
    ("cc_spans.", "trace_steps_detail"),
)
#: table-name prefix -> destination class (first match wins; anything else is other_db).
TABLE_CLASSES = (
    ("cc_flight_events", "flight_metadata"),
    ("cc_rule_versions", "rule_history_metadata"),
    ("cc_workflow", "workflow_metadata"),
    ("cc_content", "content_pair"), ("cc_pii_vault", "vault"), ("cc_plan", "tool_command_plan_text"),
    ("cc_runs", "run_title_preview"), ("cc_prompt_", "prompt_scoring"),
    ("cc_guard_events", "guard_events_message"), ("cc_guardrail_events", "guard_events_message"),
    ("cc_rule_firings", "rule_firings_matched"), ("cc_breakpoint_events", "breakpoint_trigger_detail"),
    ("cc_trace_steps", "trace_steps_detail"), ("cc_telemetry", "telemetry"), ("cc_ask_first", "ask_first_reason"),
    ("cc_tool_decision", "tool_decisions_file"), ("cc_quality_", "eval_cases_outputs"),
    ("cc_cbe_", "eval_cases_outputs"), ("cc_eval", "eval_cases_outputs"), ("cc_attachment", "attachments"),
    ("cc_a2a", "a2a_mcp_runtime"), ("cc_mcp", "a2a_mcp_runtime"), ("cc_runtime", "a2a_mcp_runtime"),
    ("cc_gateway", "a2a_mcp_runtime"), ("cc_audit", "audit_detail"),
    ("cc_context_manifest", "context_units"),  # workbench M2a: no text in any profile
)
#: file path pattern (relative to the sandbox run dir, forward slashes) -> destination class.
FILE_CLASSES = (
    (r"\.workbench-case\.json$", "workbench_artifacts"),
    (r"\.workbench-(review|report)\.json$", "workbench_evidence"),
    (r"^proxy(-\d+)?\.log$", "proxy_stderr"), (r"^dashboard\.log$", "dashboard_log"),
    (r"(^|/)outbox(/|$)", "outbox_quarantine"), (r"(^|/)debug-checkpoints(/|$)", "checkpoint"),
    (r"(^|/)checkpoint[^/]*(/|$)", "checkpoint"), (r"cc_proxy_debug[^/]*\.log(\.\d+)?$", "debug_log"),
    (r"decision-samples[^/]*$", "tool_decisions_file"), (r"(^|/)attachments?(/|$)", "attachments"),
)
PAYLOAD_CLASSES = {"otlp": "otel", "webhook": "webhooks", "export": "csv_export", "process": "proxy_stderr"}


def load(path: Path = EXPECTATIONS) -> dict:
    return json.loads(Path(path).read_text("utf-8"))


#: cc_content source types (the `#source_type` suffix scan_db adds) with their own destination class.
SOURCE_TYPE_CLASSES = {"tool_command": "tool_command_plan_text", "plan_text": "tool_command_plan_text"}


def classify(kind: str, where: str) -> str:
    if kind == "db":
        where, _, source_type = where.partition("#")
        if where.startswith("cc_content.") and source_type in SOURCE_TYPE_CLASSES:
            return SOURCE_TYPE_CLASSES[source_type]
        for prefix, cls in COLUMN_CLASSES:
            if where.startswith(prefix):
                return cls
        table = where.split(".", 1)[0]
        for prefix, cls in TABLE_CLASSES:
            if table.startswith(prefix):
                return cls
        return "other_db"
    if kind == "payload":
        return PAYLOAD_CLASSES.get(where.split(":", 1)[0], "temp_files")
    for rx, cls in FILE_CLASSES:
        if re.search(rx, where.replace("\\", "/")):
            return cls
    return "temp_files"


def cell_status(cell: str, hits: list, scanned: bool) -> str:
    if not scanned:
        return "UNVERIFIED"
    if cell in ("never", "ids_only", "encrypted"):
        return "LEAK" if hits else "PASS"
    if cell == "redacted":
        if any(h["cls"] in REDACTION_TARGETS for h in hits):
            return "LEAK"
        return "PASS" if hits else "UNEXPECTED_ABSENCE"
    if cell == "allowed":
        return "PASS" if hits else "UNEXPECTED_ABSENCE"
    raise ValueError(f"unknown cell value {cell!r}")


def leaking_hits(cell: str, hits: list) -> list:
    """The hits that make a cell a LEAK."""
    if cell in ("never", "ids_only", "encrypted"):
        return list(hits)
    if cell == "redacted":
        return [h for h in hits if h["cls"] in REDACTION_TARGETS]
    return []


def compare(expect: dict, profile: str, findings: list, scanned: dict) -> list:
    """[{row, cell, status, count, by_path, classes, variants, reason}] for one profile. `findings` are dicts with
    `dest` (destination class), `path`, `cls`, `variant`; `scanned` maps destination class -> True or a reason."""
    out = []
    for row, spec in expect["rows"].items():
        cell = spec[profile]
        hits = [f for f in findings if f["dest"] == row]
        sc = scanned.get(row)
        ok = sc is True
        status = cell_status(cell, hits, ok)
        unproven = (spec.get("unproven") or {}).get(profile)
        if status == "UNEXPECTED_ABSENCE" and unproven:
            status = "UNPROVEN"
        declared = spec.get("not_scanned") or (spec.get("unverified") or {}).get(profile)
        by_path, classes, variants = {}, {}, {}
        for h in hits:
            by_path[h["path"]] = by_path.get(h["path"], 0) + 1
            classes[h["cls"]] = classes.get(h["cls"], 0) + 1
            variants[h["variant"]] = variants.get(h["variant"], 0) + 1
        out.append({"row": row, "plan_row": spec.get("plan_row"), "cell": cell, "status": status,
                    "declared": declared if status == "UNVERIFIED" else None,
                    "count": len(hits), "leaking": len(leaking_hits(cell, hits)) if ok else 0,
                    "by_path": by_path, "classes": classes, "variants": variants,
                    "reason": (unproven if status == "UNPROVEN" else None) if ok
                    else (sc or spec.get("not_scanned") or "not scanned in this run")})
    return out


def summary(cells: list) -> dict:
    s = {k: 0 for k in STATUSES}
    for c in cells:
        s[c["status"]] += 1
    return s


def gate_failures(report: dict, exp: dict | None = None) -> list:
    """What makes `--gate` fail, one line each: a LEAK cell; an UNEXPECTED_ABSENCE in a gated column; an UNVERIFIED
    cell or a SKIPPED path not declared in expectations.json with a reason; a RAN_UNCONFIRMED path; a profile that
    did not run; a scanned table with text columns that no class covers and other_db_tables does not list."""
    exp = exp if exp is not None else load()
    listed = set(exp.get("other_db_tables", []))
    out = []
    for p, res in report.get("profiles", {}).items():
        if res.get("error"):
            out.append(f"{p}: profile error {res['error'][:120]}")
        for c in res.get("cells", []):
            if c["status"] == "LEAK" or (c["status"] == "UNEXPECTED_ABSENCE" and p in GATED_ABSENCE_PROFILES):
                out.append(f"{p}: {c['row']} {c['status']}")
            elif c["status"] == "UNVERIFIED" and not c.get("declared"):
                out.append(f"{p}: {c['row']} UNVERIFIED (not declared)")
        for name, v in res.get("paths", {}).items():
            if v.get("status") == "RAN_UNCONFIRMED":
                out.append(f"{p}: path {name} RAN_UNCONFIRMED")
            elif v.get("status") == "SKIPPED" and not v.get("declared"):
                out.append(f"{p}: path {name} SKIPPED (not declared)")
        for t, cols in sorted(res.get("db_tables", {}).items()):
            if cols and classify("db", f"{t}.x") == "other_db" and t not in listed:
                out.append(f"{p}: table {t} has text columns and no class (add it to other_db_tables or a class)")
    return out
