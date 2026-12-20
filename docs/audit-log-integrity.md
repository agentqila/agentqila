# Audit log integrity

The audit log (`cc_audit_log`) records who did what: sign-ins, setting changes, credential and role changes, erasures,
restores. This page says how a change to that record is detected, and what that does not cover.

## What is built

**A hash chain.** Every row stores the hash of the row before it in its chain and its own hash over all its fields
(time, action, resource, address, client, detail, actor, organization, position). Changing a row, removing one,
inserting one into the chain, or swapping two breaks every link after that point. A row added outside the chain
(no position, no hash, or only one of the two) is reported too, and the table refuses a new row that has only one of
them (`cc_audit_chain_columns_together`; the constraint is added `NOT VALID`, so it checks new rows and never fails an
upgrade on rows that are already there, which `audit-verify` still reports). There is one chain per organization; a
local install has a single chain.

The encoding and the check are in the Rust core (`cc_integrations::audit_chain`); the host only reads and writes
rows. The encoding is versioned and length-prefixed so two different rows can never encode to the same bytes.

**Safe under concurrent writers.** An append locks the chain's head row until the surrounding transaction ends, so
several dashboard processes writing at once get one gapless sequence. A rolled-back transaction undoes the row and the
head together. Because the lock lasts until the commit, every other audit write of that organization waits (up to 10 s,
then fails) while one transaction holds it: code that audits inside a long transaction must append right before its
commit. The identity sync, the key service and the integration workers already do (the key service commits at once).

**Check it.**

```
agentqila db audit-verify            # exit 0 intact, 1 broken, 2 could not run
agentqila db audit-verify --json
GET /api/audit/verify                       # admin or auditor; install-wide, so not for a delegated auditor
                                            # one walk at a time; an answer under 15 s old is reused
```

The result names the first broken link by chain, row id, position and a fixed reason code
(`row_hash_mismatch`, `prev_hash_mismatch`, `sequence_gap`, `sequence_repeat`, `wrong_chain`, `tail_missing`,
`head_mismatch`, `head_missing`, `unchained_row`, `prefix_rows_changed`). It never prints the contents of a row.

**Rows from before the chain** are counted once, when the first chained row is written, and reported as an *unverified
prefix*. They are never reported as verified. A plain row added after that moment is a break (`unchained_row`);
deleting a prefix row is a break (`prefix_rows_changed`).

**Upgrading.** Upgrade the dashboard and the proxy together, and stop the old processes first. Rows an old process
writes before the first chained row is written join the prefix. An old process that is still running after chaining
has started writes plain rows, and each one is reported as `unchained_row`; that break cannot be cleared, so a rolling
update that overlaps old and new writers leaves the log permanently reported as broken. There is no re-baseline
command.

**Failures are visible.** An audit row that cannot be written is logged at error level and counted
(`audit_chain.failures()`). Admin actions that go through the strict path (settings, roles, credentials, models,
judges, connectors, erasure and the like) are refused when their audit row cannot be written, instead of
proceeding unrecorded.

## Keep the head hash outside the database

Whoever can rewrite the table *and* the chain's head row can rewrite the whole chain consistently. The chain cannot
stop that; an anchor can detect it. A successful `audit-verify` prints one line per chain and a digest:

```
cc-audit-head/v1 chain=<organization> seq=<n> hash=<hex>
```

Save those lines (or just the digest) somewhere the database administrator cannot edit: a ticket, a signed log, a
separate system. Later, a rewritten chain cannot reproduce an earlier anchored head. How often to anchor is yours to
decide; daily is a reasonable default for a regulated install.

## Stop the application from changing the table

If your install separates database roles, remove the application's ability to change or delete audit rows:

```
agentqila db audit-protect --dsn <table-owner DSN> --app-role <dashboard login role>          # dry run
agentqila db audit-protect --dsn <table-owner DSN> --app-role <dashboard login role> --yes    # apply
```

It revokes UPDATE, DELETE and TRUNCATE on the audit table from `PUBLIC`, from the tenant role and from each role you
name, and INSERT, UPDATE, DELETE and TRUNCATE on the chain's head tables from the tenant role and the roles you name.
Those roles keep INSERT on the audit table, SELECT on the head tables (so `GET /api/audit/verify` still runs) and may
run the two functions that advance a chain. A tenant-role session can lock and advance only its own organization's
chain. A role that *owns* the table is reported and left alone: an owner can always grant itself the
privilege back, so revoking it would only look like protection. On an install where the dashboard connects as the table
owner (the default single-role setup), run the dashboard with a separate login role first.

## What this does not protect against

- A database superuser or the table owner rewriting the table and the chain together, unless you anchored the head.
- Rows that were never written: a request path that does not audit stays unaudited. The chain proves the rows that
  exist were not changed; it cannot prove that every event has a row.
- Rows from before the chain was switched on.
- Anyone who can stop the dashboard from writing audit rows on non-strict paths: those failures are logged and
  counted, not blocked.
