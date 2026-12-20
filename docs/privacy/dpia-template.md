# Data protection impact assessment — deployment template

Status: DRAFT / UNDER REVIEW / APPROVED / REJECTED. Owner: [ ]. DPO: [ ]. Works council: [ ]. Date/version: [ ]. Review date: [ ]. Deployment/commit: [ ]. This template is not a completed DPIA or approval to process.

## 1. Describe the processing

Controller and establishments: [ ]. Purpose and use cases: [ ]. Subjects: employees, contractors, customers or others [ ]. Data categories and special-category/secret data: [ ]. Scale, frequency and locations: [ ]. Lawful basis and employment-law review: [ ]. Why AI and why this proxy: [ ]. Decisions made using the output, including human review: [ ].

Draw or attach the actual flow: client → local/shared proxy → provider → response; include activity database, vault, checkpoint, outbox, dashboard, audit, exports, telemetry, backups and host/network logs where enabled. For each destination record owner, fields, recipients, geography, retention, key control, access and deletion method. Attach the data map and completed processor register.

## 2. Necessity, proportionality and alternatives

Can local processing, fewer fields, disabled content storage or the works-council profile meet the purpose? [ ]. Why is any per-person attribution necessary? [ ]. Is it prohibited for performance/disciplinary evaluation? [ ]. Alternative tools and residual impact: [ ]. Transparency and rights process: [ ]. Minimisation and retention rationale: [ ]. Provider training/retention terms: [ ].

## 3. Risk register

Score likelihood and severity using the organisation's scale, before and after each measure. Assign an owner, due date and verification evidence; do not mark a risk resolved merely because a setting exists.

| Risk | Potential harm | Candidate measures | Residual score / owner / evidence |
| --- | --- | --- | --- |
| Employee surveillance, chilling effects and function creep | Unfair decisions or loss of autonomy | Co-determination, explicit prohibited uses, no-recording profile, change approval | [ ] |
| Re-identification from run IDs, timestamps, project or small-team statistics | Linkable behaviour despite pseudonyms | Disable history/dimensions; assess auxiliary data; suppress unsupported anonymity claims | [ ] |
| Prompt/response disclosure or incomplete PII detection | Confidentiality or special-category exposure | Approved use cases, local filtering, provider contract, minimisation, user guidance | [ ] |
| Tenant or administrator access | Cross-tenant disclosure or misuse | RLS, access controls, least privilege, administrator oversight | [ ] |
| Provider/telemetry transfers and onward processing | Unauthorised disclosure or transfer | Approved regions/recipients, DPA, transfer assessment, collector review | [ ] |
| Key compromise or unavailable key service | Disclosure or availability loss | Key lifecycle tests, revocation/outage exercises, recovery plan | [ ] |
| Incomplete erasure or data resurrection | Rights not honoured | Reviewed scope manifest; reconcile manual exceptions; pause ingestion/replay; restore-time deletion reconciliation | [ ] |
| Incorrect quality or productivity interpretation | Unfair judgement | Prohibit individual ranking; document judge limits; human review and challenge | [ ] |

## 4. Consultation, rights and incidents

Record DPO advice, council/employee consultation where appropriate, objections and responses. Explain how subjects receive notice, exercise rights, complain and challenge decisions. Identify incident owners, escalation routes and notification assessment process. Document international-transfer assessments and processor assistance commitments.

## 5. Test and decision

Attach configuration/version, access tests, profile verification, export/erase receipts, retention and restore exercise, provider evidence, training and change-control process. List unresolved risks and compensating measures. Record whether prior supervisory-authority consultation must be considered for remaining high risk; obtain legal/DPO review.

Decision and reasons: [ ]. Conditions before rollout: [ ]. Controller sign-off: [ ]. DPO advice: [ ]. Council agreement reference: [ ]. Reassessment triggers: a new provider/region, shared deployment, recording enabled, new employee metrics, changed retention, security incident or significant feature change.
