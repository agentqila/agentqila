# Send audit events to Microsoft Sentinel

Audit events are posted as a JSON array to an Azure Monitor **Logs Ingestion** endpoint (a data collection rule feeding a custom table in the Sentinel workspace).

!!! warning "Verification"
    Not tried against Azure. The request shape follows Microsoft's Logs Ingestion API; delivery was tested against a local stand-in only. Acquiring the bearer token (an Entra ID app with the *Monitoring Metrics Publisher* role) is outside AgentQila: refresh it into the environment variable or file the reference names.

## Steps

1. Create a custom table and a data collection rule whose stream accepts the fields you want (`event_id`, `class`, `time`, `action`, `actor`, `resource_id`, `src_ip`, `detail`, `kind`, `usd`, `run_id`).
2. **Add from gallery > Microsoft Sentinel / Azure Monitor**: the data collection endpoint URL, the rule id (`dcr-...`), the stream name and a reference to a value like `Bearer <token>`.
3. **Test**, then turn it on.

Tokens expire after about an hour: use a `file:` reference that your own refresher rewrites. A `401` shows as the error class `auth` in the connector's health.
