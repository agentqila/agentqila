-- Gold: the questions the spec answers, over the silver tables (01_bronze_silver.sql).
CREATE OR REPLACE VIEW cc_otel.gold.daily_cost_by_client_model (
    day COMMENT 'UTC day', client COMMENT 'cc.client (public)', model COMMENT 'gen_ai.request.model (public)',
    cost_usd COMMENT 'cc.cost.usd summed (public)') AS
SELECT to_date(ts) AS day, client, model, SUM(value) AS cost_usd
FROM cc_otel.silver.metric_points WHERE metric = 'cc.cost.usd'
GROUP BY 1, 2, 3;

CREATE OR REPLACE VIEW cc_otel.gold.tool_decision_rates (
    day COMMENT 'UTC day', client COMMENT 'cc.client', tool COMMENT 'cc.tool (bounded)',
    command_class COMMENT 'cc.command_class (never arguments)', tool_outcome COMMENT 'cc.tool.outcome',
    calls COMMENT 'tool calls', rate COMMENT 'share of this (tool, class) on that day') AS
SELECT day, client, tool, command_class, tool_outcome, calls,
       calls / SUM(calls) OVER (PARTITION BY day, client, tool, command_class) AS rate
FROM (SELECT to_date(ts) AS day, client, tool, command_class, tool_outcome, SUM(value) AS calls
      FROM cc_otel.silver.metric_points WHERE metric = 'cc.tool.decisions'
      GROUP BY 1, 2, 3, 4, 5);

CREATE OR REPLACE VIEW cc_otel.gold.approval_drag_daily (
    day COMMENT 'UTC day', client COMMENT 'cc.client',
    wait_minutes COMMENT 'approved requests: previous response end to request (approval + tool run + client time)',
    requests COMMENT 'requests whose results were all approved') AS
SELECT to_date(ts) AS day, client, SUM(value) / 60000.0 AS wait_minutes, SUM(count) AS requests
FROM cc_otel.silver.metric_points WHERE metric = 'cc.tool.decision_gap' AND tool_outcome = 'approved'
GROUP BY 1, 2;

-- "Agent" = the client (Claude Code, Codex): agent ids are local_only and never leave the machine.
CREATE OR REPLACE VIEW cc_otel.gold.cache_efficiency_by_agent (
    day COMMENT 'UTC day', agent COMMENT 'cc.client', model COMMENT 'gen_ai.request.model',
    cache_read_share COMMENT 'cache read tokens / all input tokens') AS
SELECT to_date(ts) AS day, client AS agent, model,
       SUM(CASE WHEN token_type = 'cache_read' THEN value ELSE 0 END)
         / NULLIF(SUM(CASE WHEN token_type IN ('input', 'cache_read', 'cache_write') THEN value ELSE 0 END), 0)
         AS cache_read_share
FROM cc_otel.silver.metric_points WHERE metric = 'gen_ai.client.token.usage'
GROUP BY 1, 2, 3;
