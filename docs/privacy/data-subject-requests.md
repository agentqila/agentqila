# Reviewed data-subject access and erasure workflow

The controller verifies identity, entitlement and scope. This operator tool handles explicitly selected activity records; it does not identify a person from prompts, scan every store for personal data or complete a legal rights response automatically. Workspace membership is not proof that all activity in that workspace belongs to one person.

## Intake and scope review

Record a case reference in the controller's restricted case system, not a person's name in this manifest. Identify the subject's relevant runs using authorised records and review third-party information. Pause relevant processing when required. Map runs to directly assigned workspaces; unassigned or inherited-only roots must be reviewed and assigned before using this tool. Explicitly include descendant runs only after reviewing their ownership. Record evaluation run IDs separately from production run IDs.

```json
{
  "case_id": "DSR-2026-001",
  "org_id": "org_example",
  "workspace_id": "ws_example",
  "run_ids": ["00000000-0000-4000-8000-000000000001"],
  "eval_run_ids": []
}
```

Use one manifest per workspace. The database must be the intended application schema (its tables are found through `current_schema()`). Run as an authorised database owner, with an owner DSN in `CC_PRIVACY_ADMIN_DSN`, never in a command argument. This is a privileged administration tool, not a tenant-facing API. Do not give ordinary dashboard users the DSN or direct file access.

## Export and erase

```powershell
python scripts/privacy_request.py export --manifest case.json --output private-export.json
python scripts/privacy_request.py erase --manifest case.json --output deletion-preview.json
# Stop ingestion, background writers, replay/outbox workers and relevant restores first.
python scripts/privacy_request.py erase --manifest case.json --output deletion-receipt.json --apply --ingestion-paused
```

Every output must be a new file in an access-controlled directory. Existing files are not overwritten; POSIX creation mode is 0600. On Windows enforce directory/file ACLs separately. Exports contain personal data and protected ciphertext; store and transfer them securely, review third-party rights and remove them according to the case retention schedule. No decryption is performed. The tool does not claim that ciphertext alone satisfies an access request; authorised decryption and presentation may be needed separately.

The tool validates organisation/workspace and selected roots, rejects unknown/foreign runs, inconsistent linked workspace ownership and unreviewed descendants, and discovers current-schema activity tables linked by run/span/packet IDs. Exports and previews use a repeatable snapshot. Erasure runs in a transaction in foreign-key order; a constraint, immutability trigger or audit-receipt failure rolls the transaction back. Cyclic dependencies require manual review. Locks time out after five seconds and statements after thirty seconds. `--max-rows` defaults to 10000 and refuses oversized operations. Preview makes no deletions and creates no database receipt; export and applied erasure create content-free audit receipts with a manifest hash and row count.

The CLI flag is an operator attestation, not an automatic proof that writers are stopped. Without quiescing all relevant writers, rows can be recreated after an erase. An audit receipt may commit before an output write fails: inspect the case audit and reserved output file before retrying. Run the preview first and keep its evidence. Operators must review discovered activity tables and triggers before applying erasure.

## Mandatory coverage review

Receipts state `selected activity records only` and always include `manual_review`. Complete that review before closing the case:

- Identity/account files, principal records, tokens, group membership and sign-in records.
- Audit, security and financial retention: these are excluded from automated erasure, not declared exempt from rights. Document the actual retention basis, access and duration.
- Shared datasets, workflow versions, replay artifacts, documents or prompts containing the subject's information. A run reference does not establish ownership of every shared object.
- PII vault, checkpoints, request-ID-only events, caches and materialised/hourly rollups that cannot be safely attributed by selected run/span/packet IDs.
- Files, debug logs, outboxes, dead-letter stores, telemetry collectors, downloads and earlier exports.
- Provider-side data, hosting/support copies and backups. Request and record assistance/deletion from the relevant processors.

The existing `python -m context_compiler.cli db erase-workspace` command is a broader workspace-activity operation; it is not subject-specific and must not be used on a shared workspace merely because the requester is a member. No automatic whole-organisation erasure is supplied by this workflow.

## Retention, backups and restore

Assign a retention owner, schedule and deletion method to every destination in the data map; component TTLs alone do not prove full coverage. Keep approved scope manifests/deletion receipts in a restricted deletion register for a justified period, separate from live activity. Establish backup expiry and whether selective deletion is technically possible. If deletion is deferred in immutable recovery copies, document access restrictions, permitted recovery use, expiry and the controller's decision.

Before returning a restored database to service, keep ingestion/replay disabled, reconcile the deletion register, apply the reviewed deletion scopes to restored copies and downstream destinations, verify absence and record the exercise. Do not replay an old outbox over erased data. This is an operator runbook, not an implemented backup purge scheduler or a claim that all copies have been erased. Close a case only after reconciling the receipt and all manual exceptions and communicating the controller's decision.
