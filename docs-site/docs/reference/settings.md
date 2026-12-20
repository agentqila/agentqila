# Settings

These are the instance settings an administrator can change from **Admin console > Platform settings > Configuration** in the dashboard. They come
from a registry in the Rust core (`crates/cc-safety/src/instance_settings.rs`); a name that is not in the registry is
never editable from the UI. Secrets, file paths, the bind address, the database address, the proxy URL and
`CC_DASHBOARD_READ_ONLY` are deliberately **not** editable there: set those in the environment
([Environment variables](env-vars.md)).

## How a value is decided

For each setting the dashboard resolves, in order: the environment variable, then the value stored from the UI, then
the default. What a set environment variable means depends on the setting:

| Environment variable... | Meaning |
|---|---|
| **locks it** | The variable decides the value; the UI cannot change it |
| **sets the default** | The variable is the default; a value stored from the UI overrides it |
| **sets a ceiling** | The variable is the installation limit; the UI may only narrow it (a flag cannot be turned on when the variable says off; a number cannot go below the variable) |

Secret settings (the incident notification URL) are encrypted at rest and shown masked.

## The registry

| Name | What it does | Values | Default | Applies | Environment variable |
|---|---|---|---|---|---|
| `CC_PROXY_DEBUG` | Debug mode (holds live requests) | on or off | `off` | immediately | locks it |
| `CC_LOCAL_WORKSPACES` | Workspaces in local mode (off: one implicit workspace) | on or off | `on` | after restart | locks it |
| `CC_LOCAL_TOKEN_ENFORCEMENT` | Requests without a workspace token (local mode with workspaces) | `attribute_only` or `require_token` | `attribute_only` | immediately | locks it |
| `CC_ANOMALY` | Incident detector | on or off | `off` | immediately | sets a ceiling |
| `CC_TOKEN_EXPIRY_HOURS` | Token expiry (hours) | whole number 1 to 720 | `24` | after restart | locks it |
| `CC_DASHBOARD_CORS_ORIGINS` | Dashboard CORS origins | up to 20 comma-separated http(s) origins | empty | after restart | locks it |
| `CC_EVAL_JUDGING_CEILING` | Evaluation judging ceiling (no workspace may judge above it) | `off`, `metadata` or `content` | `content` | immediately | locks it |
| `CC_CLARITY_JUDGE_URL` | Prompt clarity judge URL | one http(s) origin | `http://localhost:11435` | after restart | locks it |
| `CC_CLARITY_JUDGE_MODEL` | Prompt clarity judge model | text, up to 200 characters | a local 4B model tag | after restart | locks it |
| `CC_CLARITY_JUDGE_TIMEOUT_S` | Prompt clarity judge time budget per chunk (seconds) | whole number 10 to 600 | `120` | after restart | locks it |
| `CC_ANOMALY_INTERVAL_S` | Incident detector: seconds between checks | whole number 30 to 86400 | `300` | immediately | sets a ceiling |
| `CC_ANOMALY_WEBHOOK_URL` | Incident detector: notification URL (secret, masked) | https URL | empty | immediately | sets the default |
| `CC_ANOMALY_WEBHOOK_KIND` | Incident detector: notification format | `webhook` or `slack` | `webhook` | immediately | sets the default |
| `CC_INCIDENT_ESCALATE_H` | Incident detector: hours unacknowledged before escalation (0 = never) | whole number 0 to 720 | `24` | immediately | sets the default |
| `CC_WIDGET_DASHBOARDS` | Widget dashboards are the default view (off: Classic is the default) | on or off | `off` | immediately | locks it |
| `CC_JUDGES_RULES` | Judges, rules and metric collections. **Runs judge models on live traffic; spends money** | on or off | `off` | immediately | sets a ceiling |
| `CC_JUDGES_KILL` | Judges kill switch: stop every judge call at once | on or off | `off` | immediately | locks it |
| `CC_JUDGES_WORKSPACE_CAP_CENTS` | Most a workspace may spend on judge calls per day (US cents) | whole number 1 to 1,000,000 | `500` | immediately | sets the default |
| `CC_RECONCILE_OK_PCT` | Invoice reconciliation: largest difference still reported as ok (percent) | whole number 0 to 50 | `1` | immediately | sets the default |
| `CC_RECONCILE_REVIEW_PCT` | Invoice reconciliation: largest difference reported as review; above it is a mismatch (percent) | whole number 1 to 100 | `5` | immediately | sets the default |
| `CC_SHADOW_RUNS` | Shadow runs: re-send a sampled request uncompressed to measure the real saving. **A second provider call; spends money** | on or off | `off` | immediately | sets a ceiling |
| `CC_SHADOW_CONSENT` | Shadow runs: the owner consents to a sampled request being re-sent | on or off | `off` | immediately | sets a ceiling |
| `CC_SHADOW_KILL` | Shadow runs kill switch: stop every shadow call at once | on or off | `off` | immediately | locks it |
| `CC_SHADOW_SAMPLE_PCT` | Shadow runs: share of requests that are sampled (percent) | whole number 0 to 100 | `1` | immediately | sets the default |
| `CC_SHADOW_CAP_CENTS` | Shadow runs: most a workspace may spend on shadow calls per day (US cents) | whole number 1 to 1,000,000 | `100` | immediately | sets the default |
| `CC_MODERN_UI` | Modern interface as the default (each person can still switch to Classic) | on or off | `off` | immediately | sets the default |
| `CC_ROLE_VIEWS` | Role-based views (shared mode; access control is unchanged) | on or off | `off` | immediately | sets the default |
| `CC_ENFORCEMENT_COVERAGE` | Enforcement coverage page and routes (read-only; off hides them). See [Enforcement coverage](../guides/enforcement-coverage.md) | on or off | `on` | immediately | sets the default |
| `CC_CONNECTORS` | Connectors to the tools you already use (auto: on in a local install, off in a shared one; nothing exists until one is configured) | `auto`, `on` or `off` | `auto` | immediately | sets the default |
| `CC_DEPLOYMENT_MODE` | Deployment mode: how applications are governed (`proxy`: through the proxy; `embedded`: inside the application, no proxy process; `hybrid`: both, one application) | `proxy`, `embedded` or `hybrid` | `proxy` | after a restart | sets the default |
| `CC_EXTENSIONS` | Extensions: install declarative packs and review, enable and remove extensions (nothing runs until one is enabled) | on or off | `off` | immediately | sets the default |
| `CC_EXTENSIONS_REMOTE` | Out-of-process extensions: this install may call an extension's own server (only hosts it declared; signed calls) | on or off | `off` | immediately | sets the default |
| `CC_COMPLIANCE_FRAMEWORKS` | Compliance frameworks: enable GDPR, SOC 2, HIPAA, ISO 27001 and EU AI Act packs, scan and attest (readiness, not certification) | on or off | `off` | immediately | sets the default |

The source of truth is the Rust file named above; if this table and the code disagree, the code wins.
