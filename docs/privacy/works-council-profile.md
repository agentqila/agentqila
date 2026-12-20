# Works-council profile and employee information

This profile is a technical starting point for an employer, its data-protection officer and its works council. It is not a certification, a signed works agreement or a finding that a deployment complies with GDPR or German employment law. Section 87(1) no. 6 of the [Betriebsverfassungsgesetz](https://www.gesetze-im-internet.de/betrvg/__87.html) addresses co-determination concerning technical monitoring of behaviour or performance. The agreement and the actual installation must be reviewed together.

## Enable the restrictive local profile

Stop the existing proxy, then start a fresh process:

```powershell
$env:CC_WORKFORCE_PROFILE = 'works_council'
$env:CC_PROXY_HOST = 'localhost'
$env:CC_INSTALL_MODE = 'local'
python proxy/cc_proxy.py
```

`CC_WORKFORCE_PROFILE` is an installation setting, not a client header or a dashboard preference. Unknown profile names, shared mode and non-loopback binding fail startup. The profile overrides conflicting recording environment settings before recorder initialization. It applies to this HTTP proxy; it does not configure embedded SDKs, another proxy, an independently running dashboard or external services. Restart is required to activate or deactivate it.

| Surface | Enforced behaviour |
| --- | --- |
| Activity database | No connection, even if the config contains a DSN |
| Telemetry packets/spans | Discarded, including in-memory packet history |
| Dashboard push and OpenTelemetry | Disabled |
| Content/debug logs and request logging | Disabled; Python logging is suppressed process-wide |
| Trace, tool-decision and workflow capture | Disabled |
| Prompt scoring/ask-first storage | Disabled |
| Rule recording and notifications (webhook/desktop/statusline) | Disabled; inline safety enforcement remains |
| Persistent compile checkpoint and debug holds | Disabled |
| Content privacy floor | Sealed |
| Lineage recorder | Disabled |
| Activity views, ranking and identity queries | Proxy GET/DELETE management routes refused |
| Health/status | Profile description and existing content-free readiness/liveness checks; no run/client/person dimensions |
| Provider calls | Messages, chat completions, Responses and compact POSTs still relay |

No pseudonymous employee identifier or aggregate performance table replaces the disabled records. A zero-recording design avoids the false assurance that a stable hash is anonymous. There is no team statistics dashboard in this profile. Shared-mode gateway, workspace budgets and attribution are unavailable because they depend on the activity database. Stored-response GET/DELETE APIs are also refused. Do not deploy this local profile as an unauthenticated shared service.

## Per-workspace telemetry modes (alternative to the zero-recording profile)

The profile above records nothing. Where an employer needs team-level figures, a workspace can instead run `aggregate_only` or `pseudonymised_controlled` (see [telemetry-schema-and-modes.md](telemetry-schema-and-modes.md)). Both store **pseudonyms**, which are personal data and not anonymous: the same person keeps one pseudonym within a storage epoch. `aggregate_only` additionally blocks per-person and per-session views (403) and hides groups below the minimum group size; `pseudonymised_controlled` keeps pseudonymised people visible and can hold a sealed copy that only two distinct custodians can release. The administrator audit log, accounts and configuration, run ids and titles stay raw. About 16 workspace-level summary routes are not floored, so a very small team exposes its own totals (follow-up S9). The German short description and works-agreement annex are in that document ("Kurzbeschreibung und Betriebsvereinbarung-Anhang"). This is a technical starting point, not legal advice and not a works agreement.

## Plain-language description for employees

Purpose: help the employee use an AI assistant, apply local request protections and relay requests to the chosen model service. The purpose does not include individual productivity comparisons, employee ranking, disciplinary evaluation or attendance monitoring.

In this profile, the proxy does not create a history of your prompts, responses, tools, run identities, individual costs or quality scores in its activity stores. It does not send that history to the dashboard or telemetry service. It does not provide a per-person activity view.

Your request and response still exist in process memory while the request is handled. Some transient conversation/run and safety state can remain in memory until the process ends. PII tokenisation is best-effort; it does not identify every person or make the whole request anonymous. The upstream provider receives request content and connection/account information under its own contract and controls. The AI client, operating system, endpoint security tools, network infrastructure and provider may keep their own histories. This profile cannot control those systems or a host administrator.

Turning this profile on does not delete old records. Existing database rows, exports, outboxes, logs and backups require a separate deletion review. Stop old proxy and dashboard processes; a process already running with recording enabled does not inherit the new environment.

Questions and rights requests: [employer/controller contact], [data-protection officer contact], [works-council contact]. Approved providers and regions: [complete before rollout]. Retention outside this proxy: [complete before rollout]. Approved use cases and prohibited data: [complete before rollout].

### Kurzbeschreibung für Beschäftigte

Dieser lokale Betriebsratsmodus speichert im Proxy keine Tätigkeitschronik mit Eingaben, Antworten, Werkzeugnutzung, individuellen Kosten oder Qualitätswerten. Er übermittelt diese Daten nicht an das Dashboard oder einen Telemetriedienst und bietet keine personenbezogene Leistungsrangliste. Die Nutzung zur individuellen Leistungs- oder Verhaltenskontrolle gehört nicht zum vereinbarten Zweck.

Anfragen und Antworten werden zur Verarbeitung im Arbeitsspeicher benötigt; vorübergehender Gesprächs- und Sicherheitszustand kann bis zum Prozessende bestehen bleiben. Der KI-Anbieter erhält weiterhin die übermittelten Inhalte und Verbindungs-/Kontodaten. Der KI-Client, das Betriebssystem und andere Infrastruktur können eigene Aufzeichnungen führen. Die Erkennung personenbezogener Angaben ist nicht vollständig; Anonymität wird nicht zugesichert. Bereits vorhandene Daten werden durch das Einschalten dieses Modus nicht gelöscht. Verantwortlicher, Datenschutzkontakt, zugelassene Anbieter, Aufbewahrungsfristen und Beschwerdewege sind vor der Einführung einzutragen.

## Works-agreement annex for negotiation

Record the controller, affected workforce, installed version/commit, approved clients/providers/regions, business purpose and prohibition on performance or disciplinary monitoring. Define who may administer the host and inspect security incidents, approval for changing this profile, employee notice, rights-request handling, retention/deletion outside the profile, and a review date. Document exceptional investigations separately, with purpose, access, duration and approval. This text contains negotiation topics; it does not grant investigation powers.

Acceptance evidence: profile status reports `activity_recording=false`; recording-conflict and network/shared-mode startup tests pass; a test request forwards while packet history remains empty; activity routes return 403; existing provider/client/host logging and historical stores have been reviewed. Have the council and DPO review the actual deployment, not only this file.
