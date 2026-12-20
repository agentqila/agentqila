# GDPR control and responsibility map

No compliance or certification claim is made. This is an implementation inventory for a customer's GDPR programme, not legal advice or a determination of lawful processing. Read the [GDPR official text](https://eur-lex.europa.eu/eli/reg/2016/679/oj) and have the controller/DPO validate the map for the installation. Legal references are a review aid; product tests establish technical behaviour only.

| Article / topic | Product evidence | Controller or deployment work still required |
| --- | --- | --- |
| 5, 6: principles and lawful basis | Content off by default; restrictive [works-council profile](works-council-profile.md); data map | Establish purpose, necessity, proportionality and lawful basis; do not assume employee consent is appropriate |
| 12–15: transparency and access | Employee description; [reviewed activity export](data-subject-requests.md) | Verify identity, discover all personal data, review other people's data, respond and track deadlines |
| 16–18, 21: correction, erasure, restriction, objection | Scoped erasure preview/apply; workspace-erasure CLI | Decide applicable rights and exceptions; stop new processing; complete shared artifacts, accounts, audit, provider and backup work |
| 20: portability where applicable | Machine-readable JSON export of stored activity | Determine applicability, attribution and redactions; this export alone is not a complete portability response |
| 25: protection by design/default | Recording minimisation, privacy floors, disabled individual views in restrictive profile | Select appropriate deployment mode, prevent alternative recording paths, document residual linkability |
| 4(5), 25, 32: pseudonymisation | Per-workspace modes `aggregate_only` / `pseudonymised_controlled` store keyed pseudonyms at write time (rotating per storage epoch), minimum group size, sealed copy with dual-control re-identification by a separate `custodian` role, retention of sealed copies and requests, operator migration job ([modes and annex](telemetry-schema-and-modes.md)) | Pseudonymised data stays personal data. Decide the mode, minimum group size, epoch, custodians and key custody; review the residual unfloored workspace-level routes (S9), the raw-by-decision stores (admin audit log, identity/config tables, run ids, titles, evaluation/dataset runs, A2A) and backups |
| 28: processors | [Processor/sub-processor register](subprocessors.md) | Determine roles; sign DPAs; verify assistance, deletion/return, confidentiality, audit and sub-processing terms |
| 30: records of processing | Data map, telemetry datasheet, DPIA processing description | Maintain a deployment-specific ROPA including purposes, subjects, categories, recipients, transfers, retention and safeguards |
| 32: security | Envelope encryption/customer-key adapters, tenant RLS, access controls, audit trail | Validate key lifecycle, operator access, backups/restores, incident response, resilience and monitoring; audit retry and complete rotation coverage remain open |
| 33–34: breaches | Security/audit evidence can support investigation | Run breach assessment, escalation, notification and communications procedures |
| 35–36: DPIA and consultation | [DPIA template](dpia-template.md) and workforce risk inventory | Determine whether assessment/consultation is required; consult DPO/council; approve residual risk before processing |
| 44–49: international transfers | Self-hosting and provider routing configuration | Verify provider/sub-processor geography, support access, transfer mechanism and supplementary measures. No automatic end-to-end residency guarantee exists |

## Limits to record explicitly

The activity export/erase tool does not infer a data subject from membership, names in prompts, agent labels or IP addresses. It is an operator-reviewed workflow for selected records, with coverage exceptions in every receipt. Shared datasets, shared workflow artifacts, security and financial records, accounts, external processors, telemetry collectors and backups need separate review. No org-wide erasure or automatic backup purging is claimed.

Existing retention mechanisms and component TTLs are not a single verified end-to-end GDPR retention service. Define a schedule covering every destination, prove deletion and replay after restore, and retain evidence. The product does not select a lawful basis, sign a DPA, determine processor roles or constrain every provider's processing region.

Use `docs/data-map.md`, `docs/telemetry-datasheet.md` and `docs/enterprise-readiness.md` alongside this map. Encryption and pseudonymisation do not, by themselves, make personal data anonymous.
