# Observability assets

Local Grafana LGTM stack for the AgentQila OTLP export (field list: `docs/telemetry-datasheet.md`).

    docker compose -f deploy/observability/docker-compose.lgtm.yml up -d

Set `"otel": {"enabled": true, "endpoint": "http://localhost:4318"}` in `cc.config.json`, restart the proxy, and open http://localhost:3000, Dashboards, AgentQila.

- Ports 4318 (collector) and 3000 (Grafana) are published on `127.0.0.1` only. Image tags are pinned.
- Credentials: this stack publishes none of its own. Grafana runs with its documented local-dev login (`admin` / `admin`); change it, or do not expose the port, before using the stack beyond your own machine.
- `otel-collector.yaml` deletes every `local_only` attribute as a second safety layer and adds none.
- For Databricks see `databricks/README.md`.
- Keep the proxy's execution trace on (leave `CC_PROXY_TRACE` unset). With `CC_PROXY_TRACE=0` the export still runs but its records carry no trace steps: every request reads `cc.outcome="ok"`, `cc.component.actions` and the upstream status are missing. The proxy logs one warning at start when it sees this combination.
- A user refusing a tool is recorded as `warned` on the `tool_decisions` step, but it is observe-only: it never makes a request `warned` (`cc.requests`, warn-level spans).

## Not tested live

These assets were checked by tests that parse them against the field catalog (names, classes, YAML validity, `docker compose config`). Nothing here has been run end to end yet:

- The pinned image tags (`otel/opentelemetry-collector-contrib:0.119.0`, `grafana/otel-lgtm:0.8.1`) were not pulled or started.
- The LGTM provisioning path (the dashboard JSON and provider file mounted under `/otel-lgtm/grafana/conf/provisioning/dashboards/`) is taken from the image's documented layout and was not confirmed in a running container.
- The Prometheus metric and label names in the dashboard are derived by rule from the catalog (dots to underscores, `_total` on counters, `_seconds` / `_milliseconds` on histograms with those units); they were not read back from a running Prometheus.
- The `transform/delete` processor (OTTL `delete_key` in resource, scope, span, span event, data point and log contexts) was not loaded by a real collector.

Run the manual check in the plan (Task 13, Step 7) before relying on any of it.
