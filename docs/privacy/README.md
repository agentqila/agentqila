# Workforce privacy and GDPR implementation pack

Start with the [works-council profile and employee information](works-council-profile.md). It provides an enforced local relay with activity recording disabled, plus English/German employee descriptions and a negotiation annex. The install example is `config/workforce/works-council.env.example`.

For per-workspace pseudonymised or aggregate-only telemetry, custody and the German works-agreement annex, see [telemetry-schema-and-modes.md](telemetry-schema-and-modes.md) and run `scripts/privacy_acceptance.py` against a scratch Postgres.

For a deployment assessment, complete the [GDPR article/control map](gdpr-article-map.md), [DPIA template](dpia-template.md) and [processor/sub-processor register](subprocessors.md). These documents do not establish a lawful basis, contract, approval, residency guarantee or compliance certification.

For rights operations, use the [reviewed data-subject export/erase runbook](data-subject-requests.md) and `scripts/privacy_request.py`. The tool processes explicitly selected activity, defaults erasure to a preview, and reports manual coverage exceptions. Historical data and external destinations are not removed by enabling the profile.
