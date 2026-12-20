-- Bronze: OTLP JSON lines as text (Auto Loader through read_files). Replace s3://YOUR-BUCKET/cc-otlp with your path.
CREATE OR REFRESH STREAMING TABLE cc_otel.bronze.otlp_metrics AS
SELECT value FROM STREAM read_files('s3://YOUR-BUCKET/cc-otlp/metrics/', format => 'text');

CREATE OR REFRESH STREAMING TABLE cc_otel.bronze.otlp_logs AS
SELECT value FROM STREAM read_files('s3://YOUR-BUCKET/cc-otlp/logs/', format => 'text');

-- One OTLP attribute value by key, as text (string, int, double or bool values).
CREATE OR REPLACE FUNCTION cc_otel.silver.attr(attrs STRING, k STRING) RETURNS STRING
RETURN (SELECT coalesce(a.value.stringValue, a.value.intValue, CAST(a.value.doubleValue AS STRING),
                        CAST(a.value.boolValue AS STRING))
        FROM (SELECT try_element_at(filter(from_json(attrs,
                'ARRAY<STRUCT<key: STRING, value: STRUCT<stringValue: STRING, intValue: STRING, doubleValue: DOUBLE, boolValue: BOOLEAN>>>'),
                x -> x.key = k), 1) AS a));

-- Silver: one row per metric data point (cumulative counters arrive as deltas: cumulativetodelta in the collector).
CREATE OR REPLACE TABLE cc_otel.silver.metric_points AS
WITH rm AS (SELECT explode(from_json(value:resourceMetrics, 'ARRAY<STRING>')) AS r FROM cc_otel.bronze.otlp_metrics),
sm AS (SELECT explode(from_json(r:scopeMetrics, 'ARRAY<STRING>')) AS s FROM rm),
ms AS (SELECT explode(from_json(s:metrics, 'ARRAY<STRING>')) AS m FROM sm),
pts AS (SELECT m:name::STRING AS metric,
               explode(from_json(coalesce(m:sum.dataPoints, m:histogram.dataPoints), 'ARRAY<STRING>')) AS p
        FROM ms)
SELECT metric,
       timestamp_micros(CAST(CAST(p:timeUnixNano AS DECIMAL(20, 0)) DIV 1000 AS BIGINT)) AS ts,
       coalesce(CAST(p:asDouble AS DOUBLE), CAST(p:asInt AS DOUBLE), CAST(p:sum AS DOUBLE)) AS value,
       CAST(p:count AS BIGINT) AS count,
       cc_otel.silver.attr(p:attributes, 'cc.client') AS client,
       cc_otel.silver.attr(p:attributes, 'gen_ai.provider.name') AS provider,
       cc_otel.silver.attr(p:attributes, 'gen_ai.request.model') AS model,
       cc_otel.silver.attr(p:attributes, 'gen_ai.token.type') AS token_type,
       cc_otel.silver.attr(p:attributes, 'cc.outcome') AS outcome,
       cc_otel.silver.attr(p:attributes, 'cc.component') AS component,
       cc_otel.silver.attr(p:attributes, 'cc.action') AS action,
       cc_otel.silver.attr(p:attributes, 'cc.tool') AS tool,
       cc_otel.silver.attr(p:attributes, 'cc.command_class') AS command_class,
       cc_otel.silver.attr(p:attributes, 'cc.tool.outcome') AS tool_outcome,
       cc_otel.silver.attr(p:attributes, 'cc.guard.rule') AS guard_rule,
       cc_otel.silver.attr(p:attributes, 'cc.guard.trigger') AS guard_trigger,
       cc_otel.silver.attr(p:attributes, 'cc.guard.mode') AS guard_mode,
       cc_otel.silver.attr(p:attributes, 'cc.guard.outcome') AS guard_outcome,
       cc_otel.silver.attr(p:attributes, 'cc.guard.action') AS guard_action
FROM pts;

-- Silver: one row per log record (tool decisions, guard firings, turn summaries).
CREATE OR REPLACE TABLE cc_otel.silver.log_records AS
WITH rl AS (SELECT explode(from_json(value:resourceLogs, 'ARRAY<STRING>')) AS r FROM cc_otel.bronze.otlp_logs),
sl AS (SELECT explode(from_json(r:scopeLogs, 'ARRAY<STRING>')) AS s FROM rl),
lr AS (SELECT explode(from_json(s:logRecords, 'ARRAY<STRING>')) AS l FROM sl)
SELECT timestamp_micros(CAST(CAST(l:timeUnixNano AS DECIMAL(20, 0)) DIV 1000 AS BIGINT)) AS ts,
       l:severityText::STRING AS severity,
       cc_otel.silver.attr(l:attributes, 'event.name') AS event_name,
       cc_otel.silver.attr(l:attributes, 'cc.client') AS client,
       cc_otel.silver.attr(l:attributes, 'cc.client.version') AS client_version,
       cc_otel.silver.attr(l:attributes, 'cc.tool') AS tool,
       cc_otel.silver.attr(l:attributes, 'cc.command_class') AS command_class,
       cc_otel.silver.attr(l:attributes, 'cc.tool.outcome') AS tool_outcome,
       CAST(cc_otel.silver.attr(l:attributes, 'cc.tool.gap_ms') AS BIGINT) AS gap_ms,
       cc_otel.silver.attr(l:attributes, 'cc.guard.rule') AS guard_rule,
       cc_otel.silver.attr(l:attributes, 'cc.guard.trigger') AS guard_trigger,
       cc_otel.silver.attr(l:attributes, 'cc.guard.action') AS guard_action,
       cc_otel.silver.attr(l:attributes, 'cc.guard.mode') AS guard_mode,
       cc_otel.silver.attr(l:attributes, 'cc.guard.outcome') AS guard_outcome,
       CAST(cc_otel.silver.attr(l:attributes, 'cc.guard.actions') AS BIGINT) AS guard_actions,
       cc_otel.silver.attr(l:attributes, 'cc.run.id') AS run_pseudonym
FROM lr;
