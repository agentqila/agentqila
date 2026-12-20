# Telemetry schema and modes: what is stored, what is shown, who can re-identify

This document is a technical starting point for an employer, its data-protection officer and its works council. It is not legal advice, not a certification and not a works agreement. The software enforces technical settings; the agreement, the lawful basis and the review of the actual installation remain with the controller. See also [works-council-profile.md](works-council-profile.md) and [gdpr-article-map.md](gdpr-article-map.md).

**Pseudonymised data is personal data** (GDPR Art. 4(5)). Whoever holds the key, or the sealed copy and its private key, can link a pseudonym to a person. This product never calls pseudonymised data anonymous and no screen or document may do so.

## The modes (per workspace)

The mode is stored per workspace (`cc_workspace_settings`, key `telemetry_schema`) and changed by a workspace administrator; every change is written to the privacy audit with digests only.

| Mode | What is stored | What is shown |
| --- | --- | --- |
| `standard` | Today's behaviour, unchanged (raw person, session and conversation identifiers) | Everything |
| `record_nothing` | The existing zero-recording profile; untouched by this work | No activity views |
| `aggregate_only` | **Pseudonyms at write time** for person, session, credential (token) and conversation identifiers | Totals and groups of at least `min_group_size` people. Every per-person and per-session route answers 403 `aggregate_only`; per-model drill-downs and time series are not returned either (charts are empty in this mode) |
| `pseudonymised_controlled` | **Pseudonyms at write time** (person, session, credential and conversation identifiers), plus a sealed copy of the person identifier when a recipient public key is configured | Pseudonymised people and sessions stay visible (as pseudonyms only); the minimum group size applies to group breakdowns |

Both non-standard modes store pseudonyms when the row is written; nothing is hidden only at display time. A pseudonym is a keyed hash (HKDF per workspace and storage epoch over the installation key). The storage epoch (`none`, `daily`, `weekly`, `monthly` (default), `quarterly`) sets how often pseudonyms rotate. Within an epoch the same person has the same pseudonym, so counting distinct people works; across epochs the pseudonyms cannot be linked to each other (key rotation unlinkability). A member's own tool-access filter therefore no longer finds rows from earlier epochs, by design.

Domain separation: person (`person:`), session (`session:`) and credential (`credential:`) pseudonyms are derived with different prefixes, so a session or credential pseudonym can never be linked to a person pseudonym.

**Credential id.** A token id is 1:1 with its principal, so storing it raw next to the pseudonymised person would re-identify the person. In both non-standard modes it is therefore pseudonymised with its own domain at every write site: `cc_run_workspaces.credential_id`, `cc_run_namespaces.assigned_by` (`token:<pseudonym>`), the proxy attribution step (`detail.credential_id` and the `token <pseudonym>:` part of its note) and the embedded runtime path (same writer). Standard mode stores the id exactly as before. The migration job converts these sites: a stored credential is raw if and only if it is a token id of that workspace (`cc_workspace_tokens`), whatever state the row's principal is in, so a rerun changes nothing.

## What stays raw, by decision

- The administrator audit log (`/api/audit`, `cc_audit_log`) and other administrator-action columns (incident actors and owners, governance events, `created_by` / `added_by`). They record what administrators changed, not employee activity. An admin sees raw actors in every mode.
- Identity and configuration tables (accounts, members, principals, tokens): configuration, not activity.
- Run ids (re-derivable from a session id; keyed run ids would break embedded idempotency) and run titles / agent names.
- `cc_runtime_hosts.principal_id`: the runtime's own application principal, not a monitored person.
- Raw operational tables, by decision (pre-existing, see the security notes): `cc_auth_events.token_id` (a token id, no principal) and `cc_mcp_sessions` (raw principal and credential of an MCP session). They are not pseudonymised by any mode.
- Evaluation and dataset runs and the agent-to-agent (A2A) tables (`origin_principal`, chain) stay raw: they are open follow-ups (the A2A gateway reads them back to authorise tasks, so its readers must change first).

## Minimum group size

Group breakdowns that can single out a person (clients, models summary, scope summary, cost totals, LLM usage by client) hide every group with fewer than `min_group_size` distinct people (default 10; engine minimum 2; the settings page warns below 5). Hidden groups are merged into one "hidden" remainder row so totals still add up, and the remainder is itself kept at or above the minimum (a single hidden group is folded into the smallest visible group so differencing does not reveal it). If the whole population is below the minimum, headline totals are blanked.

Limits to understand:

- People counts are the **maximum over day and workspace buckets**, never a sum or union across them. On multi-day windows with per-epoch pseudonyms this can **over-hide** (safe, less useful).
- Rows written before the midnight-straddle fix can count one extra person at most; there is no migration for that.
- **Population gate (S9, closes the former residual).** Workspace-level aggregate routes have no person grouping, so the group floor does not touch them. In an `aggregate_only` workspace whose people (distinct stored principals of root runs inside the current pseudonymous interval, per UTC day, **maximum over the last 30 days**, counted as the group floor counts them) are below `min_group_size` (the Rust group floor decides), a non-custodian gets: **blanked** answers (200, same JSON shape, numbers and strings null, lists empty, `population_floor` marker) on dashboard tiles that must render: `/api/stats`, `/api/safety`, `/api/proxy-ops`, `/api/guard/stops`, `/api/alerts/stuck`; **403 `aggregate_only_population`** on pure analytics: `/api/moderation`, `/api/context-analytics`, `/api/eval/production`, `/api/prompt-effectiveness`, `/api/prompt-scores`, `/api/rules/analytics`, `/api/rules/firings`. `/api/runs/ops`, `/api/runs/running`, `/api/runs/stale` and `/api/evaluation` were already refused by the aggregate-only gate. A counting error counts as below the minimum (fail closed); the answer is cached 60 s per workspace; other modes are never consulted. Limit: the count is the busiest day of 30 days, so a route read over a narrower window can still cover fewer people than the minimum.
- A client filter returns 403 on some routes in `aggregate_only` (it would single out one client).
- Repeating many differently filtered queries can still narrow a group down; no query budget exists.

## Custody and re-identification

In `pseudonymised_controlled` with a configured recipient public key, the raw person identifier is also stored sealed to that key (`enc1` token, `cc_run_workspaces.principal_sealed`). The server holds only the public key and cannot read the copy back. In `aggregate_only`, `standard` and a degraded profile there is no sealed copy.

Re-identification is a request, never a lookup:

1. A requester (an administrator) names a stored pseudonym and gives a reason of 10 to 500 characters. The reason is free text and may itself contain personal data; it is stored in plain text with the request and erased with it.
2. **Two distinct custodians**, neither of them the requester, approve.
3. A custodian releases the sealed tokens for that pseudonym (as built, any custodian may release once two distinct approvals exist, including one of the approvers): single use, time-boxed (profile `retention_days`, at most 30 days), and the custodian opens them offline with the private key (`python -m context_compiler.privacy_custody open --token ... --key-file ...`).
4. Every step appends a privacy-audit row with digests, ids and the actor name, never a raw principal, token or reason.

What the custodian can and cannot do:

- The **custodian is its own role**. A dashboard account has one role string, so a custodian cannot also be an administrator or operator: this is intended separation of duties (those who approve re-identification do not run the system).
- A custodian is created as a **local dashboard user plus a workspace membership**. Mapping a custodian role from an identity provider (IdP) is deferred.
- An **administrator gets 403 (not 404)** when trying to approve or release, so request ids cannot be probed.
- A custodian can read, approve and release. The custodian role has **no read access to the aggregate routes** (it has no read ceiling), so the exemption from the `aggregate_only` route gate is currently dead code; it is kept for a future custodian read scope. They cannot approve their own request or approve twice.
- A request is refused (same response as an unknown pseudonym) when the pseudonym has **no sealed copy**: rows migrated from raw, or written before a recipient key existed, are not re-identifiable.
- A release covers **one storage epoch**: the pseudonym belongs to that epoch, so the same person in another epoch needs its own request.
- Custody does not make the data anonymous and does not replace the controller's decision on whether a re-identification is lawful.

## Retention

Sealed copies and re-identification requests carry `expires_at` (profile `retention_days`, default 90) and are removed by the existing admin purge (`POST /api/admin/purge`); the custody purge runs independently of the main purge, so a failure of one does not skip the other. The purge runs **only through that admin route**; nothing schedules it. Recommended: call `POST /api/admin/purge` from a scheduler (cron or a Kubernetes CronJob) at least daily, otherwise expired sealed copies and requests stay until someone calls it. No global retention table is changed. Backups, exports and external destinations need their own schedule.

Every mode switch writes a privacy-audit row. A workspace with no audit row has therefore never been switched: it has been in its current mode since before any row was written, and the group floor applies no interval restriction to it (unless its profile is malformed, which fails closed). When the audit history cannot be trusted, or the profile is degraded, the floor counts no people and hides everything.

## Existing rows: the migration job

Nothing rewrites old data when a mode is switched on. The operator-run job pseudonymises a workspace's existing rows:

```
CC_METRICS_DSN=... python -m context_compiler.privacy_migrate --workspace WS            # dry run, prints counts
CC_METRICS_DSN=... python -m context_compiler.privacy_migrate --workspace WS --apply
```

It derives the non-standard intervals from the privacy audit and skips rows inside them (they are already pseudonyms), refuses when the history cannot be trusted (exit 3; pass `--cutoff ISO8601`), holds a per-workspace lock (exit 5), and exits 4 while any raw row may remain (failed, locked, unscoped, orphan or ambiguous rows). `--include-unscoped` is only safe on a single-workspace install; `--include-ambiguous` may run once per history; `--reset-state` can cause double digests and is guarded. A changed storage epoch means old rows get pseudonyms under the current epoch. Old rows in other places (backups, exports, logs) are not touched.

## Fail-closed behaviour

A stored profile that exists but is malformed, or a proxy that has not yet completed its first profile read while a database is configured, is treated as degraded `pseudonymised_controlled` (pseudonyms, no sealed copy, no page blocked). A plain read error keeps the last good value, else Standard. With a database configured and unreachable at proxy start, even standard workspaces store pseudonyms until the first successful read.

## Open limits and follow-ups

Local installs without a key store no conversation digest (conversation links are lost); unattributed telemetry rows use the default workspace's mode; the proxy polls profiles at most every 15 s; the lists `/api/users`, `/api/sessions` and `/api/account/principals` are closed to everyone except custodians of every aggregate-only workspace as soon as **any** workspace of the install is `aggregate_only`; mutating admin routes stay open so the mode can be switched back. Evaluation/dataset runs, A2A tables, the S9 population gate and the IdP custodian mapping are open.

## Verified

Output of `scripts/privacy_acceptance.py` (offline; throwaway database on a lab Postgres, dropped afterwards; run on commit 1509a6d6 plus this change). Exit code 0. It checks the same route predicate the dashboard's guard uses, the real write sites, the Rust group floor and the custody module; the HTTP-level 403 behaviour is covered by `python/tests/test_aggregate_only.py`.

```
Telemetry privacy modes, offline acceptance (17 people, groups model-alpha=10, model-beta=4, model-gamma=3, minimum group size 5)
== mode: standard
  1. stored
    run principal: RAW-LOOKING value (25 chars)
    run chain[0]: RAW-LOOKING value (25 chars)
    sealed principal copy: none
    run session id: RAW-LOOKING value (36 chars)
    sdk user id: RAW-LOOKING value (15 chars)
    sdk session id: RAW-LOOKING value (18 chars)
    tool-access principal: RAW-LOOKING value (25 chars)
    distinct stored people: 17
    [ok] standard stores today's values (unchanged)
    [ok] sealed copy only in pseudonymised_controlled with a recipient
  2. routes
    answer 403 aggregate_only (0): none
    stay open (15): /api/runs, /api/runs/{run_id}, /api/sessions, /api/users, /api/spans, /api/trace/graph, /api/series, /api/models/{model:path}/series, /api/time-use/daily, /api/audit, /api/privacy-mode, /api/telemetry/schema, /api/clients, /api/models/summary, /api/cost
    [ok] 403 aggregate_only only in aggregate_only
    [ok] audit and mode routes are never blocked
  3. group floor (minimum 5)
    not applied in standard mode
  4. raw identifier scan of every cc_* table
    [ok] standard keeps raw values (expected, nothing to hide)
== mode: aggregate_only
  1. stored
    run principal: pseudonym (16 hex)
    run chain[0]: pseudonym (16 hex)
    sealed principal copy: none
    run session id: pseudonym (16 hex)
    sdk user id: pseudonym (16 hex)
    sdk session id: pseudonym (16 hex)
    tool-access principal: pseudonym (16 hex)
    distinct stored people: 17
    [ok] person and session identifiers are pseudonyms
    [ok] pseudonyms still count 17 distinct people
    [ok] sealed copy only in pseudonymised_controlled with a recipient
  2. routes
    answer 403 aggregate_only (9): /api/runs, /api/runs/{run_id}, /api/sessions, /api/users, /api/spans, /api/trace/graph, /api/series, /api/models/{model:path}/series, /api/time-use/daily
    stay open (6): /api/audit, /api/privacy-mode, /api/telemetry/schema, /api/clients, /api/models/summary, /api/cost
    [ok] 403 aggregate_only only in aggregate_only
    [ok] audit and mode routes are never blocked
  3. group floor (minimum 5)
    shown: model-alpha: people=10 requests=10.0
    shown: (hidden): people=7 requests=7.0
    hidden keys: model-beta, model-gamma
    [ok] no shown row has fewer than 5 people
    [ok] groups of 4 and 3 people are hidden
    [ok] totals still add up through the hidden remainder (17.0 of 17)
  4. raw identifier scan of every cc_* table
    [ok] no raw identifier in any stored text
== mode: pseudonymised_controlled
  1. stored
    run principal: pseudonym (16 hex)
    run chain[0]: pseudonym (16 hex)
    sealed principal copy: present (enc1 token)
    run session id: pseudonym (16 hex)
    sdk user id: pseudonym (16 hex)
    sdk session id: pseudonym (16 hex)
    tool-access principal: pseudonym (16 hex)
    distinct stored people: 17
    [ok] person and session identifiers are pseudonyms
    [ok] pseudonyms still count 17 distinct people
    [ok] sealed copy only in pseudonymised_controlled with a recipient
  2. routes
    answer 403 aggregate_only (0): none
    stay open (15): /api/runs, /api/runs/{run_id}, /api/sessions, /api/users, /api/spans, /api/trace/graph, /api/series, /api/models/{model:path}/series, /api/time-use/daily, /api/audit, /api/privacy-mode, /api/telemetry/schema, /api/clients, /api/models/summary, /api/cost
    [ok] 403 aggregate_only only in aggregate_only
    [ok] audit and mode routes are never blocked
  3. group floor (minimum 5)
    shown: model-alpha: people=10 requests=10.0
    shown: (hidden): people=7 requests=7.0
    hidden keys: model-beta, model-gamma
    [ok] no shown row has fewer than 5 people
    [ok] groups of 4 and 3 people are hidden
    [ok] totals still add up through the hidden remainder (17.0 of 17)
  4. raw identifier scan of every cc_* table
    [ok] no raw identifier in any stored text
  5. re-identification round trip (dual control)
    [ok] admin-b (custodian=False) refused with not_found
    [ok] admin-a (custodian=True) refused with self_approval
    [ok] first custodian approval keeps it pending
    [ok] release before two approvals refused (not_approved)
    [ok] same custodian twice refused (already_approved)
    [ok] second distinct custodian approves
    [ok] admin release refused (not_found)
    [ok] released token opens offline to exactly one raw person (1 token(s))
    [ok] single use: second release refused (already_released)
    [ok] audit rows hold no raw identifier and no token
throwaway database dropped
RESULT: all checks passed
```

Run it yourself: `CC_ACCEPTANCE_DSN=postgresql://... python scripts/privacy_acceptance.py` (a role that may CREATE DATABASE; the DSN is never printed).

## Kurzbeschreibung und Betriebsvereinbarung-Anhang

Dieses Dokument ist ein technischer Ausgangspunkt für Arbeitgeber, Datenschutzbeauftragte und Betriebsrat. Es ist keine Rechtsberatung und keine Betriebsvereinbarung. Die Software setzt technische Einstellungen durch; Rechtsgrundlage, Vereinbarung und Prüfung der konkreten Installation bleiben beim Verantwortlichen (vgl. § 87 Abs. 1 Nr. 6 BetrVG).

**Pseudonymisierte Daten sind personenbezogene Daten** (Art. 4 Nr. 5 DSGVO). Sie werden nirgends als anonym bezeichnet.

### Kurzbeschreibung für Beschäftigte

- Je Arbeitsbereich gibt es vier Betriebsarten: `standard` (bisheriges Verhalten), `record_nothing` (keine Aufzeichnung), `aggregate_only` und `pseudonymised_controlled`.
- In den beiden letztgenannten Arten werden Personen-, Sitzungs- und Gesprächskennungen schon beim Speichern durch Pseudonyme ersetzt. In `aggregate_only` sind zusätzlich alle Ansichten je Person und je Sitzung gesperrt (Fehler 403); Auswertungen je Modell und Zeitreihen werden nicht angezeigt. Gruppen mit weniger als der Mindestgruppengröße (Standard 10 Personen) werden ausgeblendet und als Restgröße zusammengefasst.
- In `pseudonymised_controlled` kann, wenn ein Schlüssel hinterlegt ist, eine versiegelte Kopie der Kennung gespeichert werden. Der Server kann sie nicht lesen. Eine Re-Identifizierung braucht einen Antrag mit Begründung und die Freigabe durch zwei verschiedene Verwahrer (Rolle „custodian“), die nicht die antragstellende Person sind. Jeder Schritt wird protokolliert (ohne Klarnamen); Anträge und versiegelte Kopien werden nach der eingestellten Frist (Standard 90 Tage) gelöscht.
- Die Pseudonyme wechseln je Speicherperiode (täglich, wöchentlich, monatlich, vierteljährlich); über Perioden hinweg sind sie nicht verknüpfbar.
- Unverändert im Klartext bleiben: das Administrator-Protokoll, Konten- und Konfigurationstabellen, Lauf-Kennungen und Titel, die Kennung der Laufzeit-Hosts sowie (vorerst) Bewertungs-/Datensatzläufe und Agent-zu-Agent-Tabellen.
- Der Zweck umfasst keine individuelle Leistungs- oder Verhaltenskontrolle.

### Anhang für die Verhandlung (Themen, kein Vertragstext)

1. Betriebsart je Arbeitsbereich festlegen; wer sie ändern darf; Änderungen sind im Datenschutzprotokoll sichtbar.
2. Mindestgruppengröße festlegen (Empfehlung nicht unter 5; die Oberfläche warnt darunter). Zu beachten: etwa 16 arbeitsbereichsweite Summenansichten (u. a. /api/stats, /api/safety, /api/moderation, /api/guard/stops, /api/runs/ops) haben keine Personengruppierung und werden **nicht** gefiltert; ein sehr kleines Team legt dort eigene Summen offen. Folgearbeit: „S9 Populationsgrenze“.
3. Verwahrer benennen (eigene Rolle, kann nicht zugleich Administrator sein, Funktionstrennung); Anlegen als lokaler Dashboard-Nutzer mit Arbeitsbereichs-Mitgliedschaft; Zuordnung über den Identitätsanbieter ist noch nicht verfügbar. Zuständigkeit für die Aufbewahrung des privaten Schlüssels regeln.
4. Voraussetzungen und Fristen einer Re-Identifizierung, Vier-Augen-Prinzip, Information der betroffenen Person, Dokumentation.
5. Aufbewahrung (Standard 90 Tage) auch für Sicherungen, Exporte und externe Ziele; Umgang mit Altdaten über das Migrationswerkzeug (`privacy_migrate`, zuerst Probelauf).
6. Bekannte Grenzen: Die Zählung der Personen als Maximum je Tag/Arbeitsbereich kann bei mehrtägigen Zeiträumen zu viel ausblenden; Zeilen vor der Korrektur des Mitternachtsübergangs können eine Person zu viel zählen; wiederholte Abfragen mit Filtern können Gruppen eingrenzen.
7. Prüfdatum und Prüfnachweis: Ausgabe von `scripts/privacy_acceptance.py` und Prüfung der tatsächlichen Installation durch Betriebsrat und Datenschutzbeauftragte.
