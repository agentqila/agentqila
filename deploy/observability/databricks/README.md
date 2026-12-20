# AgentQila telemetry in Databricks

Documentation and SQL only: nothing in the package talks to Databricks. The path is OTLP → collector `file` exporter → object storage → Auto Loader → silver tables → gold views.

1. Run an OpenTelemetry Collector (contrib build) with `otel-collector-databricks.yaml`. It receives AQ's OTLP/HTTP export on 4318, deletes every `local_only` attribute (a second safety layer; it adds no attribute), converts cumulative metrics to deltas (so gold views can `SUM`), and writes OTLP JSON lines under `/data/otlp/{traces,metrics,logs}/`. Publish port 4318 on `127.0.0.1` only unless you put authentication in front of it.
2. Sync `/data/otlp/` to your bucket (for example `aws s3 sync /data/otlp s3://YOUR-BUCKET/cc-otlp`, or mount the bucket at `/data/otlp`).
3. In Databricks SQL, create the catalog and schemas `cc_otel.bronze`, `cc_otel.silver` and `cc_otel.gold`. Then run, in order:
   - `01_bronze_silver.sql`: streaming bronze tables via `read_files` (Auto Loader), plus silver tables with one column per catalogued attribute. Replace `s3://YOUR-BUCKET/cc-otlp` with your path.
   - `02_gold_views.sql`: `daily_cost_by_client_model`, `tool_decision_rates`, `approval_drag_daily`, `cache_efficiency_by_agent`. "Agent" is the client (Claude Code, Codex): agent ids never leave the machine.
   - `03_catalog_tags.sql`: Unity Catalog tags and comments carrying each column's field name and export class from the data sheet (`docs/telemetry-datasheet.md`).
4. Refresh the silver tables on a schedule (a Databricks job running the `CREATE OR REPLACE TABLE` statements), and re-run `03_catalog_tags.sql` after each replace.

Pseudonymized columns (`run_pseudonym`) group by run without revealing which run it is. The key that would reverse them never leaves the machine that produced them.

## Not tested live

Nothing in this folder has been run against Databricks or a real collector. It is checked only by tests that parse the files against the field catalog.

- The SQL (`from_json` on nested OTLP objects, the `attr` function, `read_files`, the tag statements) has not been executed in a workspace; expect to adjust syntax to your runtime version.
- The collector config (`file` exporter, `cumulativetodelta` on histograms, the `transform/delete` processor) was not started. `cumulativetodelta` with histogram data points in particular is unverified: check that `sum` and `count` arrive as deltas before trusting the gold views.
- The OTLP JSON field names the silver SQL reads (`resourceMetrics`, `dataPoints`, `timeUnixNano`, `asDouble`, `asInt`) follow the OTLP JSON specification and were not compared with real collector output.
