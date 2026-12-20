-- AgentQila telemetry schema — applied idempotently on first connection

CREATE TABLE IF NOT EXISTS cc_telemetry (
    id              BIGSERIAL PRIMARY KEY,
    packet_id       UUID NOT NULL UNIQUE,
    agent_id        VARCHAR(255) NOT NULL,
    environment     VARCHAR(50) NOT NULL DEFAULT 'development',
    span_id         UUID,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Compression metrics
    input_tokens    INTEGER NOT NULL,
    output_tokens   INTEGER NOT NULL,
    compression_ratio REAL NOT NULL,
    quality_score   REAL NOT NULL,
    latency_ms      REAL NOT NULL,

    -- Safety metrics
    pii_count       INTEGER NOT NULL DEFAULT 0,
    pii_types       TEXT[],
    pii_redacted    BOOLEAN NOT NULL DEFAULT FALSE,
    secrets_count   INTEGER NOT NULL DEFAULT 0,
    blocked         BOOLEAN NOT NULL DEFAULT FALSE,

    -- Source tracking
    source_type     VARCHAR(20) NOT NULL DEFAULT 'llm_call',
    source_name     VARCHAR(255),

    -- Guardrails
    guardrail_triggered BOOLEAN NOT NULL DEFAULT FALSE,
    guardrail_action    VARCHAR(20) DEFAULT '',
    guardrail_rule      VARCHAR(255) DEFAULT '',

    -- Quality sub-scores
    completeness        REAL DEFAULT 1.0,
    redundancy_removed  REAL DEFAULT 0.0,
    structure_preserved REAL DEFAULT 1.0,

    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_telemetry_agent ON cc_telemetry(agent_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_env ON cc_telemetry(environment, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_source ON cc_telemetry(source_type, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_timestamp ON cc_telemetry(timestamp DESC);

CREATE TABLE IF NOT EXISTS cc_spans (
    id              BIGSERIAL PRIMARY KEY,
    span_id         UUID NOT NULL UNIQUE,
    agent_id        VARCHAR(255) NOT NULL,
    environment     VARCHAR(50) NOT NULL DEFAULT 'development',
    start_time      TIMESTAMPTZ NOT NULL,
    end_time        TIMESTAMPTZ,
    call_count      INTEGER NOT NULL DEFAULT 0,

    avg_quality     REAL,
    min_quality     REAL,
    quality_trend   REAL[],

    total_input_tokens  INTEGER NOT NULL DEFAULT 0,
    total_output_tokens INTEGER NOT NULL DEFAULT 0,
    tokens_saved        INTEGER NOT NULL DEFAULT 0,

    total_pii           INTEGER NOT NULL DEFAULT 0,
    total_secrets       INTEGER NOT NULL DEFAULT 0,

    total_hallucinations INTEGER DEFAULT 0,
    tool_calls_total     INTEGER DEFAULT 0,
    tool_calls_valid     INTEGER DEFAULT 0,

    task_completed  BOOLEAN,
    error_patterns  TEXT[],

    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_spans_agent ON cc_spans(agent_id, start_time DESC);
CREATE INDEX IF NOT EXISTS idx_spans_env ON cc_spans(environment, start_time DESC);

CREATE TABLE IF NOT EXISTS cc_guardrail_events (
    id              BIGSERIAL PRIMARY KEY,
    packet_id       UUID,
    span_id         UUID,
    agent_id        VARCHAR(255) NOT NULL,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    rule_name       VARCHAR(255) NOT NULL,
    action_taken    VARCHAR(20) NOT NULL,
    source_type     VARCHAR(20) NOT NULL,
    source_name     VARCHAR(255),
    detail          TEXT
);

CREATE INDEX IF NOT EXISTS idx_guardrail_agent ON cc_guardrail_events(agent_id, timestamp DESC);

CREATE TABLE IF NOT EXISTS cc_cbe_evaluations (
    id                      BIGSERIAL PRIMARY KEY,
    packet_id               UUID,
    span_id                 UUID,
    agent_id                VARCHAR(255) NOT NULL,
    timestamp               TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    overall_score           REAL,
    groundedness_score      REAL,
    hallucination_score     REAL,
    relevancy_score         REAL,
    policy_score            REAL,
    policy_violation_count  INTEGER NOT NULL DEFAULT 0,
    signal_count            INTEGER NOT NULL DEFAULT 0,
    latency_us              INTEGER,
    breakdown               JSONB
);

CREATE INDEX IF NOT EXISTS idx_cbe_eval_agent ON cc_cbe_evaluations(agent_id, timestamp DESC);

-- Automated quality-drift alerts: a periodic background check (see
-- _DashboardDB.check_quality_drift / the dashboard's startup task) compares
-- a recent window of cc_cbe_evaluations.overall_score against an earlier
-- baseline window per agent, and writes a row here when the recent average
-- drops more than the configured threshold — turning "someone has to go
-- look at the data" into an actual, queryable alert history.
CREATE TABLE IF NOT EXISTS cc_quality_alerts (
    id              BIGSERIAL PRIMARY KEY,
    agent_id        VARCHAR(255) NOT NULL,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    recent_avg      REAL NOT NULL,
    baseline_avg    REAL NOT NULL,
    delta_pct       REAL NOT NULL,
    recent_count    INTEGER NOT NULL,
    baseline_count  INTEGER NOT NULL,
    window_minutes  INTEGER NOT NULL,
    baseline_hours  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quality_alerts_agent ON cc_quality_alerts(agent_id, timestamp DESC);
-- Outcome evaluation (plan 2026-11-07, Task 14): a second alert source, judged production scores per client, agent and
-- metric. Existing rows and the CBE check are the defaults: source 'cbe', no client, no metric, no workspace.
ALTER TABLE cc_quality_alerts ADD COLUMN IF NOT EXISTS source       TEXT NOT NULL DEFAULT 'cbe';
ALTER TABLE cc_quality_alerts ADD COLUMN IF NOT EXISTS client       TEXT NOT NULL DEFAULT '';
ALTER TABLE cc_quality_alerts ADD COLUMN IF NOT EXISTS metric       TEXT NOT NULL DEFAULT '';
ALTER TABLE cc_quality_alerts ADD COLUMN IF NOT EXISTS workspace_id TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS cc_content (
    packet_id       UUID PRIMARY KEY,
    original_text   TEXT NOT NULL,
    compressed_text TEXT NOT NULL,
    original_tokens INTEGER NOT NULL,
    compressed_tokens INTEGER NOT NULL,
    source_type     VARCHAR(20) NOT NULL,
    source_name     VARCHAR(255),
    protection      VARCHAR(16),
    restorable      BOOLEAN NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_content_created ON cc_content(created_at DESC);

-- How stored content was protected (security plan S6): 'redacted' or 'tokenized'; NULL = written before protection
-- existed (raw text; the dashboard redacts it on read). restorable: the vault gives back the exact original.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_content' AND column_name = 'protection') THEN
        ALTER TABLE cc_content ADD COLUMN IF NOT EXISTS protection VARCHAR(16);
        ALTER TABLE cc_content ADD COLUMN IF NOT EXISTS restorable BOOLEAN NOT NULL DEFAULT FALSE;
    END IF;
END $$;

-- One row per real LLM call, from the provider's own usage numbers.
CREATE TABLE IF NOT EXISTS cc_llm_usage (
    id                  BIGSERIAL PRIMARY KEY,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    agent_id            VARCHAR(255) NOT NULL DEFAULT '',
    span_id             UUID,
    model               VARCHAR(100) NOT NULL DEFAULT '',
    input_tokens        INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    request_bytes_original INTEGER NOT NULL DEFAULT 0,
    request_bytes_sent  INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_llm_usage_created ON cc_llm_usage(created_at DESC);
-- Part of cache_write_tokens written to the 1-hour cache (billed 2x input instead
-- of 1.25x). 0 on rows recorded before this column existed.
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0;
-- Request latency in ms: arrival at the proxy -> the reply's usage received (streams: message_stop).
-- NULL on rows recorded before this column existed (never 0 for "unknown").
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS latency_ms INTEGER;
-- C3 R4: TRUE when the row is the proxy's estimate, not the provider's usage (a streamed Responses call that ended
-- without a terminal usage event: input = forwarded bytes / 4, output = streamed text bytes / 4, no cache read).
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS estimated BOOLEAN NOT NULL DEFAULT FALSE;
-- Thinking vs acting: how output_tokens splits across thinking, answer text and tool calls (output_split_basis says
-- how: measured/estimated/none), and which harness made the call. 0 / '' on rows recorded before these columns.
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS thinking_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS text_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS tool_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS output_split_basis VARCHAR(12) NOT NULL DEFAULT '';
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS harness VARCHAR(16) NOT NULL DEFAULT '';
-- Proxy hardening (D5/D10): how a streamed reply ended and how far its usage numbers can be trusted. Fixed status
-- words, not content: completion complete/incomplete/failed/blocked/client_gone (cc_proxy_core::completion), termination
-- terminal_event/missing_finish_reason/eof/client_disconnect/upstream_error/idle_timeout/deadline/provider_incomplete/
-- policy_block/parse_error (each <= 32 chars), usage_basis
-- measured/partial/estimated/missing. NULL on rows recorded before these columns existed.
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS completion VARCHAR(16);
-- Plan 2026-11-08 S6: the allow-list row a call was routed to, and whether its model had no price (never charged the
-- default price). NULL on rows recorded without a CC_UPSTREAMS_FILE table, or before these columns.
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS upstream_id VARCHAR(40);
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS unpriced BOOLEAN;
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS termination VARCHAR(32);
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS usage_basis VARCHAR(16);
-- Overview trend: what the proxy itself added to the request, in ms (arrival -> forwarded upstream, minus any wait the
-- debug mode held the request for). NULL on rows recorded before this column existed; 0 or NULL both read as "not recorded".
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS proxy_overhead_ms REAL;
-- Overview trend: one row per request the proxy debug mode held and then released (forward, reject or stop). Facts only:
-- when, which run, how long (seconds) and how it ended. Written by the proxy on release; never read on the request path.
CREATE TABLE IF NOT EXISTS cc_debug_holds (
    id        BIGSERIAL PRIMARY KEY,
    ts        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    run_id    UUID,
    held_s    DOUBLE PRECISION NOT NULL DEFAULT 0,
    outcome   VARCHAR(16) NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_debug_holds_ts ON cc_debug_holds(ts);
-- Proxy hardening Task 11 (D8): the outbox idempotency key (cc_proxy_core::outbox derive_key, <= 80 bytes); a
-- replayed row is inserted ON CONFLICT DO NOTHING, so a crash between commit and ack never writes it twice.
-- NULL on rows recorded before the column.
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS idem_key VARCHAR(80);
-- Its unique index is NOT created here (this file runs in one transaction and would lock the table): the proxy
-- creates it at start with CREATE UNIQUE INDEX CONCURRENTLY, best effort (docs/configuration.md, one-off
-- migration); idem_key is set and deduplicated only once that index exists.
-- Time analytics: milliseconds the reply spent thinking, writing the answer and producing tool requests, and how the
-- figures were got (output_timing_basis: 'measured' from stream event times, 'estimated' from the token split).
-- Milliseconds and a fixed label, not content. NULL on rows recorded before these columns and when not timed.
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS thinking_ms INTEGER;
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS answer_ms INTEGER;
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS tool_request_ms INTEGER;
ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS output_timing_basis VARCHAR(16);

CREATE TABLE IF NOT EXISTS cc_ab_tests (
    id              BIGSERIAL PRIMARY KEY,
    test_id         UUID NOT NULL UNIQUE,
    agent_id        VARCHAR(255) NOT NULL,
    query           TEXT NOT NULL,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Run A (with CC)
    a_span_id       UUID,
    a_tool_calls    INTEGER NOT NULL DEFAULT 0,
    a_input_tokens  INTEGER NOT NULL DEFAULT 0,
    a_output_tokens INTEGER NOT NULL DEFAULT 0,
    a_response_len  INTEGER NOT NULL DEFAULT 0,

    -- Run B (without CC)
    b_tool_calls    INTEGER NOT NULL DEFAULT 0,
    b_total_tokens  INTEGER NOT NULL DEFAULT 0,
    b_response_len  INTEGER NOT NULL DEFAULT 0,

    -- Comparison
    tokens_saved    INTEGER NOT NULL DEFAULT 0,
    savings_pct     REAL NOT NULL DEFAULT 0.0,
    quality_verdict VARCHAR(100) DEFAULT '',

    -- Timing
    a_time_ms       REAL DEFAULT 0,
    b_time_ms       REAL DEFAULT 0,

    -- Run A quality scores
    a_groundedness      REAL DEFAULT 1.0,
    a_relevancy         REAL DEFAULT 1.0,
    a_hallucinations    INTEGER DEFAULT 0,
    a_completeness      REAL DEFAULT 1.0,
    a_overall           REAL DEFAULT 1.0,

    -- Run B quality scores
    b_groundedness      REAL DEFAULT 1.0,
    b_relevancy         REAL DEFAULT 1.0,
    b_hallucinations    INTEGER DEFAULT 0,
    b_completeness      REAL DEFAULT 1.0,
    b_overall           REAL DEFAULT 1.0
);

CREATE INDEX IF NOT EXISTS idx_ab_tests_time ON cc_ab_tests(timestamp DESC);

CREATE TABLE IF NOT EXISTS cc_audit_log (
    id              BIGSERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    action          VARCHAR(50) NOT NULL,
    resource_id     VARCHAR(255),
    ip_address      VARCHAR(45),
    user_agent      VARCHAR(500),
    detail          TEXT,
    actor           VARCHAR(255) NOT NULL DEFAULT 'unknown'
);
CREATE INDEX IF NOT EXISTS idx_audit_time ON cc_audit_log(timestamp DESC);

-- Idempotent migrations: add quality + timing columns to cc_ab_tests if absent
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='cc_ab_tests' AND column_name='a_time_ms') THEN
        ALTER TABLE cc_ab_tests ADD COLUMN a_time_ms REAL DEFAULT 0;
        ALTER TABLE cc_ab_tests ADD COLUMN b_time_ms REAL DEFAULT 0;
        ALTER TABLE cc_ab_tests ADD COLUMN a_groundedness REAL DEFAULT 1.0;
        ALTER TABLE cc_ab_tests ADD COLUMN a_relevancy REAL DEFAULT 1.0;
        ALTER TABLE cc_ab_tests ADD COLUMN a_hallucinations INTEGER DEFAULT 0;
        ALTER TABLE cc_ab_tests ADD COLUMN a_completeness REAL DEFAULT 1.0;
        ALTER TABLE cc_ab_tests ADD COLUMN a_overall REAL DEFAULT 1.0;
        ALTER TABLE cc_ab_tests ADD COLUMN b_groundedness REAL DEFAULT 1.0;
        ALTER TABLE cc_ab_tests ADD COLUMN b_relevancy REAL DEFAULT 1.0;
        ALTER TABLE cc_ab_tests ADD COLUMN b_hallucinations INTEGER DEFAULT 0;
        ALTER TABLE cc_ab_tests ADD COLUMN b_completeness REAL DEFAULT 1.0;
        ALTER TABLE cc_ab_tests ADD COLUMN b_overall REAL DEFAULT 1.0;
    END IF;
END $$;

-- Human annotations table
CREATE TABLE IF NOT EXISTS cc_annotations (
    id              BIGSERIAL PRIMARY KEY,
    span_id         UUID NOT NULL,
    packet_id       UUID,
    rating          VARCHAR(10) NOT NULL,  -- 'good', 'bad', 'neutral'
    note            TEXT DEFAULT '',
    annotator       VARCHAR(255) DEFAULT 'anonymous',
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_annotations_span ON cc_annotations(span_id);

-- Idempotent migrations: add session_id and user_id to cc_telemetry and cc_spans
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='cc_telemetry' AND column_name='session_id') THEN
        ALTER TABLE cc_telemetry ADD COLUMN session_id VARCHAR(255) DEFAULT '';
        ALTER TABLE cc_telemetry ADD COLUMN user_id VARCHAR(255) DEFAULT '';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='cc_spans' AND column_name='session_id') THEN
        ALTER TABLE cc_spans ADD COLUMN session_id VARCHAR(255) DEFAULT '';
        ALTER TABLE cc_spans ADD COLUMN user_id VARCHAR(255) DEFAULT '';
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_telemetry_session ON cc_telemetry(session_id) WHERE session_id IS NOT NULL AND session_id != '';
CREATE INDEX IF NOT EXISTS idx_telemetry_user ON cc_telemetry(user_id) WHERE user_id IS NOT NULL AND user_id != '';
CREATE INDEX IF NOT EXISTS idx_spans_session ON cc_spans(session_id) WHERE session_id IS NOT NULL AND session_id != '';
CREATE INDEX IF NOT EXISTS idx_spans_user ON cc_spans(user_id) WHERE user_id IS NOT NULL AND user_id != '';

-- Migration: add metadata JSONB to cc_spans for agent info (LLM model, agent type, features)
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='cc_spans' AND column_name='metadata') THEN
        ALTER TABLE cc_spans ADD COLUMN metadata JSONB DEFAULT '{}';
    END IF;
END $$;

-- Dataset management tables
CREATE TABLE IF NOT EXISTS cc_datasets (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        VARCHAR(255) NOT NULL,
    description TEXT DEFAULT '',
    row_count   INTEGER DEFAULT 0,
    created_at  TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS cc_dataset_rows (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    dataset_id  UUID REFERENCES cc_datasets(id) ON DELETE CASCADE,
    row_index   INTEGER NOT NULL,
    input_text  TEXT NOT NULL,
    metadata    JSONB DEFAULT '{}',
    created_at  TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS cc_dataset_runs (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    dataset_id  UUID REFERENCES cc_datasets(id) ON DELETE CASCADE,
    level       VARCHAR(5) NOT NULL,
    status      VARCHAR(20) DEFAULT 'pending',
    results     JSONB DEFAULT '[]',
    aggregate   JSONB DEFAULT '{}',
    created_at  TIMESTAMPTZ DEFAULT NOW()
);

-- status holds "error: <message>" on failure; 20 chars was too narrow (the
-- error UPDATE itself would fail, leaving the run stuck at 'running').
-- Idempotent: re-running ALTER ... TYPE to the same type is a no-op.
ALTER TABLE cc_dataset_runs ALTER COLUMN status TYPE VARCHAR(200);

CREATE TABLE IF NOT EXISTS cc_breakpoint_events (
    id              BIGSERIAL PRIMARY KEY,
    breakpoint_id   UUID NOT NULL,
    span_id         UUID,
    packet_id       UUID,
    agent_id        VARCHAR(255),
    trigger_type    VARCHAR(50) NOT NULL,
    trigger_detail  JSONB,
    mode            VARCHAR(10) NOT NULL,
    action_taken    VARCHAR(50) NOT NULL,
    resolution      VARCHAR(50),
    pause_duration_ms INTEGER,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_breakpoint_events_span ON cc_breakpoint_events(span_id);
CREATE INDEX IF NOT EXISTS idx_breakpoint_events_agent ON cc_breakpoint_events(agent_id, created_at DESC);

-- Persistent audit log (extended schema with username and structured fields)
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='cc_audit_log' AND column_name='username') THEN
        ALTER TABLE cc_audit_log ADD COLUMN username VARCHAR(255) NOT NULL DEFAULT '';
        ALTER TABLE cc_audit_log ADD COLUMN resource VARCHAR(500) DEFAULT '';
        ALTER TABLE cc_audit_log ADD COLUMN ip VARCHAR(50) DEFAULT '';
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS idx_audit_user ON cc_audit_log(username, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_audit_action ON cc_audit_log(action, timestamp DESC);

-- Who did it (security plan S4). Rows written before this column existed say 'unknown'.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_audit_log' AND column_name = 'actor') THEN
        ALTER TABLE cc_audit_log ADD COLUMN actor VARCHAR(255) NOT NULL DEFAULT 'unknown';
    END IF;
END $$;
-- idx_audit_actor is built CONCURRENTLY by runs.RUN_INDEX_STATEMENTS (an explicit step).

-- Which org wrote the row (shared mode). Additive: rows written before this column stay NULL (the platform operator's
-- view only). Added with no default (no table rewrite), then the default is set for new rows: the single org of the
-- session (app.org_ids), else NULL. rls.py's policy on this table keeps an org's admin to the org's own rows.
CREATE OR REPLACE FUNCTION cc_audit_org() RETURNS text LANGUAGE sql STABLE AS $f$
SELECT CASE WHEN coalesce(current_setting('app.org_ids', true), '') NOT IN ('', '*')
             AND position(',' in current_setting('app.org_ids', true)) = 0
            THEN current_setting('app.org_ids', true) END
$f$;
ALTER TABLE cc_audit_log ADD COLUMN IF NOT EXISTS org_id VARCHAR(255);
ALTER TABLE cc_audit_log ALTER COLUMN org_id SET DEFAULT cc_audit_org();
-- Audit log hash chain (audit_chain.py; the encoding and the walk are Rust: cc_integrations::audit_chain).
CREATE TABLE IF NOT EXISTS cc_audit_chain_heads (
    chain       VARCHAR(255) PRIMARY KEY,
    seq         BIGINT NOT NULL DEFAULT 0,
    head_hash   VARCHAR(64) NOT NULL DEFAULT '0000000000000000000000000000000000000000000000000000000000000000',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_audit_chain_meta (
    id              BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    prefix_max_id   BIGINT NOT NULL,
    prefix_rows     BIGINT NOT NULL,
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
DO $cc_chain$
DECLARE path text := 'pg_catalog, ' || quote_ident(current_schema()) || ', pg_temp';
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_audit_log' AND column_name = 'row_hash') THEN
        ALTER TABLE cc_audit_log ADD COLUMN IF NOT EXISTS chain_seq BIGINT,
                                 ADD COLUMN IF NOT EXISTS prev_hash VARCHAR(64),
                                 ADD COLUMN IF NOT EXISTS row_hash VARCHAR(64);
    END IF;
    -- a row has both chain columns or neither (rows already in the table that break this stay, and verify reports them)
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_audit_chain_columns_together'
                   AND conrelid = to_regclass('cc_audit_log')) THEN
        ALTER TABLE cc_audit_log ADD CONSTRAINT cc_audit_chain_columns_together
            CHECK ((chain_seq IS NULL) = (row_hash IS NULL)) NOT VALID;
    END IF;
    EXECUTE format($fn$
        CREATE OR REPLACE FUNCTION cc_audit_chain_lock(p_chain text) RETURNS TABLE(seq bigint, head_hash text)
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = %s AS $body$
        BEGIN
            IF current_setting('role') = 'cc_tenant' AND p_chain <> COALESCE(cc_audit_org(), '') THEN
                RAISE EXCEPTION 'audit chain is not this session''s' USING ERRCODE = '42501';
            END IF;
            INSERT INTO cc_audit_chain_heads (chain) VALUES (p_chain) ON CONFLICT (chain) DO NOTHING;
            -- the unchained prefix: the rows that exist when the FIRST chained row is written, counted once
            IF NOT EXISTS (SELECT 1 FROM cc_audit_chain_meta) THEN
                INSERT INTO cc_audit_chain_meta (prefix_max_id, prefix_rows)
                    SELECT COALESCE(MAX(id), 0), COUNT(*) FROM cc_audit_log WHERE chain_seq IS NULL OR row_hash IS NULL
                    ON CONFLICT (id) DO NOTHING;
            END IF;
            RETURN QUERY SELECT h.seq, h.head_hash::text FROM cc_audit_chain_heads h WHERE h.chain = p_chain FOR UPDATE;
        END $body$
    $fn$, path);
    EXECUTE format($fn$
        CREATE OR REPLACE FUNCTION cc_audit_chain_advance(p_chain text, p_seq bigint, p_hash text) RETURNS bigint
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = %s AS $body$
        BEGIN
            IF current_setting('role') = 'cc_tenant' AND p_chain <> COALESCE(cc_audit_org(), '') THEN
                RAISE EXCEPTION 'audit chain is not this session''s' USING ERRCODE = '42501';
            END IF;
            UPDATE cc_audit_chain_heads SET seq = p_seq, head_hash = p_hash, updated_at = NOW()
                WHERE chain = p_chain AND seq = p_seq - 1;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'audit chain head moved' USING ERRCODE = '40001';
            END IF;
            RETURN p_seq;
        END $body$
    $fn$, path);
    REVOKE ALL ON FUNCTION cc_audit_chain_lock(text) FROM PUBLIC;
    REVOKE ALL ON FUNCTION cc_audit_chain_advance(text, bigint, text) FROM PUBLIC;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_tenant') THEN
        GRANT EXECUTE ON FUNCTION cc_audit_chain_lock(text) TO cc_tenant;
        GRANT EXECUTE ON FUNCTION cc_audit_chain_advance(text, bigint, text) TO cc_tenant;
    END IF;
END $cc_chain$;
CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_chain_seq ON cc_audit_log (COALESCE(org_id, ''), chain_seq)
    WHERE chain_seq IS NOT NULL;

-- PII tokenization vault (see python/context_compiler/vault.py's PiiVault).
-- Scoped by conversation_id, not just token: two conversations' minted
-- tokens are kept apart so one conversation's detokenize pass can only ever
-- reverse tokens it minted itself, never another conversation's.
-- encrypted_value is AES-256-GCM ciphertext (_core.encrypt) — the vault
-- itself never stores the real PII value in plaintext.
CREATE TABLE IF NOT EXISTS cc_pii_vault (
    conversation_id TEXT NOT NULL,
    token           TEXT NOT NULL,
    encrypted_value TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (conversation_id, token)
);
CREATE INDEX IF NOT EXISTS idx_pii_vault_created ON cc_pii_vault(created_at);

-- Latest activity per span (dashboard run status); without it Postgres walks
-- the whole telemetry table by time for every run.
CREATE INDEX IF NOT EXISTS idx_telemetry_span_time ON cc_telemetry (span_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_spans_start ON cc_spans (start_time DESC);

-- Prompt scoring (docs/superpowers/specs/2026-10-09-prompt-scoring-design.md)
CREATE TABLE IF NOT EXISTS cc_prompt_versions (
    hash        VARCHAR(16) PRIMARY KEY,
    kind        VARCHAR(10) NOT NULL,
    agent_id    VARCHAR(255) NOT NULL DEFAULT '',
    text        TEXT NOT NULL,
    tokens      INTEGER NOT NULL DEFAULT 0,
    first_seen  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS cc_prompt_scores (
    hash        VARCHAR(16) NOT NULL,
    dimension   VARCHAR(20) NOT NULL,
    score       SMALLINT,
    findings    JSONB NOT NULL DEFAULT '[]',
    judge_model VARCHAR(200) NOT NULL DEFAULT '',
    scored_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (hash, dimension)
);

CREATE TABLE IF NOT EXISTS cc_prompt_usage (
    span_id         UUID NOT NULL,
    hash            VARCHAR(16) NOT NULL,
    kind            VARCHAR(10) NOT NULL,
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    last_used       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (span_id, hash)
);
CREATE INDEX IF NOT EXISTS idx_prompt_usage_hash ON cc_prompt_usage(hash);
CREATE INDEX IF NOT EXISTS idx_prompt_usage_conv ON cc_prompt_usage(conversation_id, kind);

CREATE TABLE IF NOT EXISTS cc_ask_first_events (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    span_id         UUID,
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    user_hash       VARCHAR(16) NOT NULL DEFAULT '',
    mode            VARCHAR(10) NOT NULL,
    p_ambiguous     REAL,
    clarity         SMALLINT,
    questions       JSONB NOT NULL DEFAULT '[]',
    action          VARCHAR(12) NOT NULL,   -- passed | would_ask | asked | overridden | error
    latency_ms      REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_ask_first_created ON cc_ask_first_events(created_at DESC);

-- Task readiness (plan 2026-11-08-task-readiness B3): one row per assessment of one instruction version, linked to
-- its run. No message content: questions are kept under the privacy mode. Additive; cc_ask_first_events stays for
-- history. Workspace-scoped ('' in local mode); RLS shape `direct` (rls.TENANCY).
CREATE TABLE IF NOT EXISTS cc_readiness (
    id                        UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id              VARCHAR(48) NOT NULL DEFAULT '',
    run_id                    UUID,
    turn_seq                  INTEGER,
    span_id                   UUID,
    instruction_key           VARCHAR(16) NOT NULL,
    instruction_version       VARCHAR(16) NOT NULL,
    version_seq               INTEGER NOT NULL DEFAULT 1,
    mode                      VARCHAR(8) NOT NULL,      -- off | local | warn | review
    trigger                   VARCHAR(20) NOT NULL,     -- new_task | material_change | sensitive_workflow
    local_results             JSONB NOT NULL DEFAULT '[]',
    evaluator_config_id       VARCHAR(64),
    evaluator_model           TEXT,
    evaluator_destination     TEXT,                     -- local | proxy | remote:<host>
    input_tokens              INTEGER,
    output_tokens             INTEGER,
    cost_usd                  DOUBLE PRECISION,
    latency_ms                REAL,
    wait_ms                   REAL NOT NULL DEFAULT 0,
    verdict                   VARCHAR(24),              -- ready | needs_clarification | not_authorized | capability_missing | unavailable
    reason_codes              TEXT[] NOT NULL DEFAULT '{}',
    questions                 JSONB NOT NULL DEFAULT '[]',
    clarification_ref         UUID,
    status                    VARCHAR(16) NOT NULL,     -- pending | done | late | obsolete | cancelled | timed_out | skipped_budget | skipped_breaker
    agent_acted_before_result BOOLEAN,
    created_at                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at              TIMESTAMPTZ
);
-- How the stored questions were protected (privacy mode at write: standard | sealed | encrypted); NULL = recorded
-- before this column existed, so never shown as text (R5 review).
ALTER TABLE cc_readiness ADD COLUMN IF NOT EXISTS questions_protection VARCHAR(12);
CREATE INDEX IF NOT EXISTS idx_readiness_instruction ON cc_readiness(workspace_id, instruction_key, version_seq);
CREATE INDEX IF NOT EXISTS idx_readiness_run ON cc_readiness(run_id);
CREATE INDEX IF NOT EXISTS idx_readiness_created ON cc_readiness(workspace_id, created_at DESC);
-- A workspace's readiness override (task readiness R4, B9): {"mode": ...}, never below the install minimum.
CREATE TABLE IF NOT EXISTS cc_readiness_settings (
    workspace_id VARCHAR(48) PRIMARY KEY,
    settings     JSONB NOT NULL DEFAULT '{}',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   VARCHAR(255) NOT NULL DEFAULT 'system'
);

-- Evaluation judging switch (Settings > Evaluation): one row per workspace. settings = the stored UI values
-- ({evaluation_judging, judge_provider, ...}); state = the scheduler's last run (counts and codes, never content).
-- The key is never stored: judge_key_env holds only the NAME of the environment variable.
CREATE TABLE IF NOT EXISTS cc_eval_judging_settings (
    workspace_id VARCHAR(48) PRIMARY KEY,
    settings     JSONB NOT NULL DEFAULT '{}',
    state        JSONB NOT NULL DEFAULT '{}',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   VARCHAR(255) NOT NULL DEFAULT 'system'
);

-- Online quality thresholds (eval_quality.py): per workspace, {defaults: {metric: {enabled, floor, margin, min_n}},
-- agents: {agent: {metric: {...}}}, window}. Numbers and metric names only, never content.
CREATE TABLE IF NOT EXISTS cc_eval_quality_thresholds (
    workspace_id VARCHAR(48) PRIMARY KEY,
    settings     JSONB NOT NULL DEFAULT '{}',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   VARCHAR(255) NOT NULL DEFAULT 'system'
);

-- Async evaluation pipeline (phase E8, eval_pipeline.py): one job per (finished run, metric unit). state is queued,
-- claimed (visibility timeout in claimed_until), done, failed, dead (attempts used up) or skipped_<reason>
-- (coverage_off, metadata, sealed, encrypted, no_content, not_measurable, too_large, budget, backpressure, duplicate).
-- charge_usd is the reservation while claimed and the settled spend after; the daily and monthly ceilings count it.
-- Content-free: ids, counts, codes and money only.
CREATE TABLE IF NOT EXISTS cc_eval_jobs (
    job_id          BIGSERIAL PRIMARY KEY,
    workspace_id    VARCHAR(48) NOT NULL,
    run_id          VARCHAR(64) NOT NULL,
    metric          VARCHAR(48) NOT NULL,
    state           VARCHAR(32) NOT NULL DEFAULT 'queued',
    priority        INTEGER NOT NULL DEFAULT 1,
    why             VARCHAR(24) NOT NULL DEFAULT '',
    agent           VARCHAR(200) NOT NULL DEFAULT '',
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    claimed_until   TIMESTAMPTZ,
    reason          VARCHAR(300) NOT NULL DEFAULT '',
    charge_usd      DOUBLE PRECISION NOT NULL DEFAULT 0,
    charged_at      TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at     TIMESTAMPTZ,
    UNIQUE (workspace_id, run_id, metric)
);
CREATE INDEX IF NOT EXISTS idx_eval_jobs_claim ON cc_eval_jobs(workspace_id, state, priority DESC, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_eval_jobs_charged ON cc_eval_jobs(workspace_id, charged_at) WHERE charge_usd > 0;
CREATE INDEX IF NOT EXISTS idx_eval_jobs_run ON cc_eval_jobs(run_id);

-- Admin-editable instance settings (dashboard/instance_settings.py): one install-wide row per setting, the value the
-- UI stored. A set environment variable still wins. Platform table: only the system connection reads or writes it.
CREATE TABLE IF NOT EXISTS cc_instance_settings (
    name       TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by TEXT NOT NULL DEFAULT 'system'
);

-- Execution trace (cost & safety control plane, phase 1): one row per CC
-- component that touched a proxied request. Append-only. action is one of
-- skipped | applied | warned | blocked | passed | error.
CREATE TABLE IF NOT EXISTS cc_trace_steps (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_id      UUID NOT NULL,
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    agent_id        VARCHAR(255) NOT NULL DEFAULT '',
    span_id         UUID,
    seq             SMALLINT NOT NULL,
    component       VARCHAR(32) NOT NULL,
    action          VARCHAR(12) NOT NULL,
    decision        TEXT NOT NULL DEFAULT '',
    tokens_before   INTEGER NOT NULL DEFAULT 0,
    tokens_after    INTEGER NOT NULL DEFAULT 0,
    duration_ms     REAL NOT NULL DEFAULT 0,
    detail          JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_trace_steps_request ON cc_trace_steps(request_id, seq);
CREATE INDEX IF NOT EXISTS idx_trace_steps_created ON cc_trace_steps(created_at DESC);
-- Link telemetry packets and LLM usage rows to the proxied request that produced them.
-- Guarded so a normal start does not take a table lock once the column exists.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='cc_telemetry' AND column_name='request_id') THEN
        ALTER TABLE cc_telemetry ADD COLUMN IF NOT EXISTS request_id UUID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='cc_llm_usage' AND column_name='request_id') THEN
        ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS request_id UUID;
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS idx_llm_usage_request ON cc_llm_usage(request_id);

-- Run block: wait at most 5 s for a table lock instead of queueing behind a long transaction
-- (and blocking every writer queued behind us). LOCAL: ends with this transaction.
SET LOCAL lock_timeout = '5s';
-- Runs (docs/superpowers/specs/2026-10-10-run-centric-dashboard-design.md): one row per Claude Code
-- session (or conversation) and per subagent run, with running totals added per request.
CREATE TABLE IF NOT EXISTS cc_runs (
    run_id                UUID PRIMARY KEY,
    parent_run_id         UUID,
    tool_use_id           VARCHAR(64) NOT NULL DEFAULT '',
    session_id            VARCHAR(64) NOT NULL DEFAULT '',
    client                VARCHAR(32) NOT NULL DEFAULT '',
    provider              VARCHAR(32) NOT NULL DEFAULT '',
    title                 VARCHAR(200) NOT NULL DEFAULT '',
    cwd                   TEXT NOT NULL DEFAULT '',
    model                 VARCHAR(100) NOT NULL DEFAULT '',
    models                JSONB NOT NULL DEFAULT '{}',
    started_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    requests              INTEGER NOT NULL DEFAULT 0,
    turns                 INTEGER NOT NULL DEFAULT 0,
    input_tokens          BIGINT NOT NULL DEFAULT 0,
    cache_read_tokens     BIGINT NOT NULL DEFAULT 0,
    cache_write_tokens    BIGINT NOT NULL DEFAULT 0,
    cache_write_1h_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens         BIGINT NOT NULL DEFAULT 0,
    cost_usd              DOUBLE PRECISION NOT NULL DEFAULT 0,
    cache_misses          INTEGER NOT NULL DEFAULT 0,
    miss_cost_usd         DOUBLE PRECISION NOT NULL DEFAULT 0,
    warned                INTEGER NOT NULL DEFAULT 0,
    blocked               INTEGER NOT NULL DEFAULT 0,
    errors                INTEGER NOT NULL DEFAULT 0,
    compression_tokens_saved BIGINT NOT NULL DEFAULT 0,
    compression_tokens_added BIGINT NOT NULL DEFAULT 0,
    compression_usd_saved    DOUBLE PRECISION NOT NULL DEFAULT 0,
    compression_approx_requests INTEGER NOT NULL DEFAULT 0,
    retries               INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_runs_started ON cc_runs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_parent ON cc_runs(parent_run_id);
CREATE INDEX IF NOT EXISTS idx_runs_cost ON cc_runs(cost_usd DESC);
-- Run Advisor: fixes the user marked applied (docs/superpowers/specs/2026-10-12-run-advisor-design.md).
-- finding_key = rule || ':' || discriminator (advisor.finding_key).
CREATE TABLE IF NOT EXISTS cc_advisor_actions (
    finding_key   VARCHAR(240) PRIMARY KEY,
    rule          VARCHAR(32) NOT NULL,
    discriminator VARCHAR(200) NOT NULL DEFAULT '',
    applied_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    run_id        UUID,
    note          VARCHAR(500) NOT NULL DEFAULT ''
);
-- Runaway guard (docs/superpowers/specs/2026-10-12-runaway-guard-design.md): warnings and blocks, written off the
-- request path by the proxy; root_run_id lets a session's events be read in one index scan.
CREATE TABLE IF NOT EXISTS cc_guard_events (
    id            BIGSERIAL PRIMARY KEY,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    run_id        UUID,
    root_run_id   UUID,
    request_id    UUID,
    kind          VARCHAR(32) NOT NULL,
    action        VARCHAR(8) NOT NULL,
    message       TEXT NOT NULL DEFAULT '',
    usd           DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_guard_events_created ON cc_guard_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_guard_events_run ON cc_guard_events(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_guard_events_root ON cc_guard_events(root_run_id, created_at);
-- Guard limits the user changed on the dashboard (one row per limit; defaults live in context_compiler.guard).
CREATE TABLE IF NOT EXISTS cc_guard_settings (
    scope         VARCHAR(32) PRIMARY KEY,
    warn          DOUBLE PRECISION,
    block         DOUBLE PRECISION,
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Runs the user stopped from the dashboard (a root stops its whole session); deleting the row resumes it.
CREATE TABLE IF NOT EXISTS cc_guard_stops (
    run_id        UUID PRIMARY KEY,
    stopped_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    note          VARCHAR(200) NOT NULL DEFAULT ''
);
-- Guard rules (cc-rules): one row per rule (the full rule JSON in `rule`; id/version/builtin/updated_* are the row's own),
-- notification channels, and a log of every rule firing. Additive only.
CREATE TABLE IF NOT EXISTS cc_rules (
    id            TEXT PRIMARY KEY,
    rule          JSONB NOT NULL,
    version       INTEGER NOT NULL DEFAULT 1,
    builtin       BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS cc_rule_channels (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    config        JSONB NOT NULL DEFAULT '{}',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_rule_firings (
    id            BIGSERIAL PRIMARY KEY,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    rule_id       TEXT NOT NULL,
    rule_version  INTEGER NOT NULL DEFAULT 1,
    run_id        UUID,
    root_run_id   UUID,
    request_id    TEXT NOT NULL DEFAULT '',
    trigger       TEXT NOT NULL DEFAULT '',
    mode          TEXT NOT NULL DEFAULT '',
    matched       JSONB NOT NULL DEFAULT '{}',
    actions       JSONB NOT NULL DEFAULT '[]',
    outcome       TEXT NOT NULL DEFAULT ''
);
-- Small key/value notes of the rules subsystem (key 'migration': when guard settings were migrated, what was skipped).
CREATE TABLE IF NOT EXISTS cc_rule_meta (
    key           TEXT PRIMARY KEY,
    value         JSONB NOT NULL DEFAULT '{}',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_rule_firings_root ON cc_rule_firings(root_run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_rule_firings_rule ON cc_rule_firings(rule_id, created_at);
-- The dashboard's 7-day counts and the first firing (where the old guard events end).
CREATE INDEX IF NOT EXISTS idx_rule_firings_created ON cc_rule_firings(created_at);
-- Run keys on fact tables, and the cc_spans columns that used to exist only in init-db.sql.
-- Guarded (per schema) so a normal start takes no table lock once the columns exist.
-- cc_guardrail_events gets the columns too, written by the interceptor guardrail hook via emit_guardrail.
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['cc_telemetry', 'cc_llm_usage', 'cc_trace_steps', 'cc_cbe_evaluations',
                             'cc_guardrail_events', 'cc_prompt_usage', 'cc_ask_first_events'] LOOP
        IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = t)
           AND NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                           AND table_name = t AND column_name = 'run_id') THEN
            EXECUTE format('ALTER TABLE %I ADD COLUMN IF NOT EXISTS run_id UUID', t);
        END IF;
        IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = t)
           AND NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                           AND table_name = t AND column_name = 'turn_seq') THEN
            EXECUTE format('ALTER TABLE %I ADD COLUMN IF NOT EXISTS turn_seq INTEGER', t);
        END IF;
    END LOOP;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'parent_span_id') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS parent_span_id UUID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'conversation_id') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS conversation_id VARCHAR(255) DEFAULT '';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'kind') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS kind VARCHAR(20) DEFAULT 'run';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'name') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS name VARCHAR(255) DEFAULT '';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'run_id') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS run_id UUID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'turn_seq') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS turn_seq INTEGER;
    END IF;
    -- Compression savings per run (tokens removed by AQ's pipeline, est. $ at the blended input price).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'compression_usd_saved') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS compression_tokens_saved BIGINT NOT NULL DEFAULT 0,
                            ADD COLUMN IF NOT EXISTS compression_tokens_added BIGINT NOT NULL DEFAULT 0,
                            ADD COLUMN IF NOT EXISTS compression_usd_saved DOUBLE PRECISION NOT NULL DEFAULT 0;
    END IF;
    -- Requests whose savings the backfill estimated from older per-component trace rows (live deltas add 0).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'compression_approx_requests') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS compression_approx_requests INTEGER NOT NULL DEFAULT 0;
    END IF;
    -- Requests that re-sent the run's current turn prompt (runs.RunContext.retry).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'retries') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS retries INTEGER NOT NULL DEFAULT 0;
    END IF;
    -- Subagent runs: the spawning Task/Agent call's description and subagent_type (runs.agent_label).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'agent_name') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS agent_name VARCHAR(200) NOT NULL DEFAULT '',
                            ADD COLUMN IF NOT EXISTS agent_type VARCHAR(64) NOT NULL DEFAULT '';
    END IF;
    -- Rule tags a run carries (guard rules with the tag action).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'tags') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';
    END IF;
    -- Who started the run (runs.run_origin): human | agent_message | subagent | script | unknown, plus the
    -- sender's name for an agent message. Labels only, never message text.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'origin') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS origin VARCHAR(24) NOT NULL DEFAULT 'unknown',
                            ADD COLUMN IF NOT EXISTS origin_sender VARCHAR(64) NOT NULL DEFAULT '';
    END IF;
    -- The content privacy mode the run ran under (privacy_mode.py): standard | encrypted | sealed. A label only.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'privacy_mode') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS privacy_mode VARCHAR(12) NOT NULL DEFAULT 'standard';
    END IF;
    -- Which way in (runs.path): proxy | embedded | gateway | hybrid. Set when the run is written; NULL on runs written
    -- before the label existed (shown as 'not recorded', never guessed).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'path') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS path VARCHAR(12);
    END IF;
    -- How the usage rows of an embedded run were uploaded (trust data): signed | unsigned | mixed (an unsigned batch makes it
    -- mixed). NULL on proxy runs and on runs written before the column existed.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'ingest_trust') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS ingest_trust VARCHAR(10);
    END IF;
    -- Why an origin stayed 'unknown' (runs.run_origin_reason): continued | hook | notification | nudge | no_prompt.
    -- Set going forward only; NULL on older rows and on decided origins. Adding it also runs the one-time legacy
    -- clean-up: runs that started before the first classified run have origin 'unknown' only because the origin column
    -- was added with that default; they become 'legacy' (and an empty client 'legacy'). A real client name is kept.
    -- The boundary is read from the data, so a fresh install (no classified run yet) changes nothing, and the block
    -- never runs again once the column exists.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_runs' AND column_name = 'origin_reason') THEN
        ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS origin_reason VARCHAR(16),
                            ADD COLUMN IF NOT EXISTS client VARCHAR(32) NOT NULL DEFAULT '';  -- the clean-up below reads it
        UPDATE cc_runs SET origin = 'legacy', client = CASE WHEN client = '' THEN 'legacy' ELSE client END
        WHERE origin = 'unknown'
          AND started_at < (SELECT MIN(started_at) FROM cc_runs WHERE origin NOT IN ('unknown', 'legacy'));
    END IF;
    -- Who wrote the instruction a CBE evaluation was judged against (runs_human_turn_prompt): human |
    -- agent_message | subagent | notification | ... | none. A label only, never message text; NULL on older rows.
    IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema()
               AND table_name = 'cc_cbe_evaluations')
       AND NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                       AND table_name = 'cc_cbe_evaluations' AND column_name = 'prompt_kind') THEN
        ALTER TABLE cc_cbe_evaluations ADD COLUMN IF NOT EXISTS prompt_kind VARCHAR(24);
    END IF;
    -- the caller-stated X-CC-Agent value of a proxied request (bounded; Rust validates it when the run is attributed)
    ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS agent_header VARCHAR(64);
    -- A shell tool span's allow-listed command heads (cc_safety::command_head: executable plus subcommand, joined with
    -- " ; ", never an argument), so the Run Advisor can name the slow kind of command. NULL for other spans and older rows.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'command_head') THEN
        ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS command_head VARCHAR(255);
    END IF;
END $$;
-- Stale-result truncation (CC_STALE_TRUNCATE): a workspace's running estimated extra cache cost for one UTC month
-- (workspace_id '' in local mode). Additive: one row per workspace and month.
CREATE TABLE IF NOT EXISTS cc_stale_truncate_month (
    workspace_id  VARCHAR(48) NOT NULL DEFAULT '',
    month         CHAR(7) NOT NULL,
    extra_usd     DOUBLE PRECISION NOT NULL DEFAULT 0,
    warned        BOOLEAN NOT NULL DEFAULT FALSE,
    capped        BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, month)
);
-- Quality monitoring (docs/superpowers/plans/2026-11-05-quality-monitoring.md): content-free hourly aggregates of the
-- rework signals per arm (MAIN / CANARY / SHADOW), written additively by every proxy replica. scope 'workspace' has
-- run_id '' ; scope 'run' carries the run. workspace_id '' in local mode. cost_units = price-weighted input-token
-- equivalents (relative, not USD). Counts only, never content.
CREATE TABLE IF NOT EXISTS cc_quality_signals (
    window_start  TIMESTAMPTZ NOT NULL,
    scope         VARCHAR(12) NOT NULL,
    workspace_id  VARCHAR(48) NOT NULL DEFAULT '',
    run_id        VARCHAR(64) NOT NULL DEFAULT '',
    feature       VARCHAR(32) NOT NULL DEFAULT 'stale_truncate',
    arm           VARCHAR(8) NOT NULL,
    requests      BIGINT NOT NULL DEFAULT 0,
    retries       BIGINT NOT NULL DEFAULT 0,
    calls         BIGINT NOT NULL DEFAULT 0,
    rework        BIGINT NOT NULL DEFAULT 0,
    refetch       BIGINT NOT NULL DEFAULT 0,
    results       BIGINT NOT NULL DEFAULT 0,
    errors        BIGINT NOT NULL DEFAULT 0,
    cuts          BIGINT NOT NULL DEFAULT 0,
    cost_units    BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (window_start, scope, workspace_id, run_id, feature, arm)
);
CREATE INDEX IF NOT EXISTS idx_quality_signals_window ON cc_quality_signals(feature, scope, window_start DESC);
-- The persisted on/tripped state of a lossy feature (the automatic off-switch). One row per feature and workspace
-- ('' = install-wide). A trip is one UPDATE ... WHERE state <> 'tripped', so exactly one replica raises the alert.
CREATE TABLE IF NOT EXISTS cc_feature_switches (
    feature       VARCHAR(32) NOT NULL,
    workspace_id  VARCHAR(48) NOT NULL DEFAULT '',
    state         VARCHAR(12) NOT NULL DEFAULT 'active',
    reason        VARCHAR(64) NOT NULL DEFAULT '',
    detail        JSONB NOT NULL DEFAULT '{}',
    tripped_at    TIMESTAMPTZ,
    reset_at      TIMESTAMPTZ,
    reset_by      VARCHAR(100) NOT NULL DEFAULT '',
    evaluated_at  TIMESTAMPTZ,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (feature, workspace_id)
);
-- Cache-miss guard (docs/superpowers/plans/2026-11-04-cache-miss-guard.md): one row per predicted or observed
-- prompt-cache miss. Ids, cause and numbers only, never content. est_usd is NULL when the model has no price.
CREATE TABLE IF NOT EXISTS cc_cache_misses (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    run_id          UUID,
    root_run_id     UUID,
    request_id      UUID,
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    model           VARCHAR(100) NOT NULL DEFAULT '',
    cause           VARCHAR(24) NOT NULL,
    action          VARCHAR(12) NOT NULL DEFAULT '',
    prefix_tokens   INTEGER NOT NULL DEFAULT 0,
    est_usd         DOUBLE PRECISION,
    priced          BOOLEAN NOT NULL DEFAULT TRUE,
    ttl_1h          BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS idx_cache_misses_created ON cc_cache_misses(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_cache_misses_conv ON cc_cache_misses(conversation_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_cache_misses_run ON cc_cache_misses(run_id);


-- Content privacy modes (privacy_mode.py, decision D9): scope 'org' is the floor; any other scope is a workspace's
-- override (never looser than the floor). Mode names only, no content.
CREATE TABLE IF NOT EXISTS cc_privacy_settings (
    scope       VARCHAR(64) PRIMARY KEY,
    mode        VARCHAR(12) NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  VARCHAR(255) NOT NULL DEFAULT ''
);

-- Opt-in full command capture (tool_command_capture.py): a workspace row's capture_tool_commands (NULL = off) and the
-- org row's allow_tool_command_capture (NULL = allowed). A row made only for these flags has mode '' (not a mode).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_privacy_settings' AND column_name = 'capture_tool_commands') THEN
        ALTER TABLE cc_privacy_settings ADD COLUMN IF NOT EXISTS capture_tool_commands BOOLEAN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_privacy_settings' AND column_name = 'allow_tool_command_capture') THEN
        ALTER TABLE cc_privacy_settings ADD COLUMN IF NOT EXISTS allow_tool_command_capture BOOLEAN;
    END IF;
END $$;

-- Opt-in plan and todo text capture (plan_text_capture.py): a workspace row's capture_plan_text (NULL = off) and the
-- org row's allow_plan_text_capture (NULL = allowed). A row made only for these flags has mode '' (not a mode).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_privacy_settings' AND column_name = 'capture_plan_text') THEN
        ALTER TABLE cc_privacy_settings ADD COLUMN IF NOT EXISTS capture_plan_text BOOLEAN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_privacy_settings' AND column_name = 'allow_plan_text_capture') THEN
        ALTER TABLE cc_privacy_settings ADD COLUMN IF NOT EXISTS allow_plan_text_capture BOOLEAN;
    END IF;
END $$;

-- Tool decisions (governed telemetry, phase B): one row per tool call the client sent a result for.
CREATE TABLE IF NOT EXISTS cc_tool_decisions (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_id      UUID NOT NULL,
    run_id          UUID,
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    agent_id        VARCHAR(255) NOT NULL DEFAULT '',
    client          VARCHAR(32) NOT NULL DEFAULT '',
    client_version  VARCHAR(32) NOT NULL DEFAULT '',
    tool_use_id     VARCHAR(64) NOT NULL DEFAULT '',
    tool            VARCHAR(128) NOT NULL DEFAULT '',
    command_class   VARCHAR(32) NOT NULL DEFAULT '',
    outcome         VARCHAR(16) NOT NULL,
    interrupted     BOOLEAN NOT NULL DEFAULT FALSE,
    gap_ms          INTEGER,
    prev_request_id UUID
);
CREATE INDEX IF NOT EXISTS idx_tool_decisions_created ON cc_tool_decisions(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tool_decisions_run ON cc_tool_decisions(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_tool_decisions_request ON cc_tool_decisions(request_id);
CREATE INDEX IF NOT EXISTS idx_tool_decisions_tool_use ON cc_tool_decisions(tool_use_id) WHERE tool_use_id <> '';

-- Client-reported tool events (docs/client-tool-events.md): a hook or wrapper says a tool ran. Content free: the
-- record schema is validated in Rust (cc_telemetry::client_event). session_digest is a digest of the client's session
-- id, never the id; no command text, arguments, paths or output. Best effort, not signed.
CREATE TABLE IF NOT EXISTS cc_client_tool_events (
    id             BIGSERIAL PRIMARY KEY,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    event_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    workspace_id   VARCHAR(64) NOT NULL DEFAULT 'ws_default',
    client         VARCHAR(16) NOT NULL,
    client_version VARCHAR(32) NOT NULL DEFAULT '',
    session_digest VARCHAR(18) NOT NULL DEFAULT '',
    tool_use_id    VARCHAR(64) NOT NULL DEFAULT '',
    tool           VARCHAR(128) NOT NULL DEFAULT '',
    command_class  VARCHAR(32) NOT NULL DEFAULT '',
    phase          VARCHAR(16) NOT NULL,
    duration_ms    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_client_tool_events_at ON cc_client_tool_events(event_at DESC);
CREATE INDEX IF NOT EXISTS idx_client_tool_events_use ON cc_client_tool_events(tool_use_id) WHERE tool_use_id <> '';

-- Governed handoff decisions (cc-handoff-gov decision records, schema cc.handoff.decision/1): ids, verdicts,
-- reasons and rule versions. Never content: items appear as ids and keyed digests, findings as type and count.
-- expires_at (unix seconds) is when the package stops being replayable; the replay set is rebuilt from it on start.
CREATE TABLE IF NOT EXISTS cc_handoff_decisions (
    id            BIGSERIAL PRIMARY KEY,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decision_id   VARCHAR(64) NOT NULL UNIQUE,
    project       VARCHAR(128) NOT NULL,
    package_id    VARCHAR(128) NOT NULL DEFAULT '',
    sender        VARCHAR(128) NOT NULL DEFAULT '',
    recipient     VARCHAR(128) NOT NULL DEFAULT '',
    verdict       VARCHAR(8) NOT NULL,
    verified      BOOLEAN NOT NULL,
    policy_digest VARCHAR(64) NOT NULL DEFAULT '',
    expires_at    BIGINT NOT NULL DEFAULT 0,
    record        JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_handoff_decisions_created ON cc_handoff_decisions(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_handoff_decisions_package ON cc_handoff_decisions(package_id);
CREATE INDEX IF NOT EXISTS idx_handoff_decisions_project ON cc_handoff_decisions(project, verdict, expires_at);

-- Operator actions on the handoff governor (clearing the blocked set): who, why, how many entries. No content.
CREATE TABLE IF NOT EXISTS cc_handoff_operator_events (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    project         VARCHAR(128) NOT NULL,
    actor           VARCHAR(256) NOT NULL,
    action          VARCHAR(64) NOT NULL,
    reason          TEXT NOT NULL,
    cleared_entries INTEGER NOT NULL DEFAULT 0,
    watermark       BIGINT NOT NULL DEFAULT 0,
    record          JSONB NOT NULL
);
-- watermark: for a clear_blocked event, the project's highest cc_handoff_decisions.id at clear time; a restart
-- restores only block decisions above it. (The ALTER upgrades a table created before the column existed.)
ALTER TABLE cc_handoff_operator_events ADD COLUMN IF NOT EXISTS watermark BIGINT NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_handoff_operator_events_project ON cc_handoff_operator_events(project, created_at DESC);

-- Attachment events (attachment-aware compilation, stage 1): uploads and occurrences, content-free.
CREATE TABLE IF NOT EXISTS cc_attachment_events (
    id                   BIGSERIAL PRIMARY KEY,
    event_id             UUID,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_id           UUID NOT NULL,
    run_id               UUID,
    event                VARCHAR(12) NOT NULL,
    api                  VARCHAR(16) NOT NULL DEFAULT '',
    model                VARCHAR(128) NOT NULL DEFAULT '',
    position             VARCHAR(64) NOT NULL DEFAULT '',
    block                VARCHAR(32) NOT NULL DEFAULT '',
    source               VARCHAR(16) NOT NULL DEFAULT '',
    inspection           VARCHAR(16) NOT NULL DEFAULT '',
    media_type           VARCHAR(100),
    sniffed_type         VARCHAR(64),
    extension            VARCHAR(8),
    bytes                BIGINT,
    width                INTEGER,
    height               INTEGER,
    attachment_id        VARCHAR(24),
    name_digest          VARCHAR(32),
    reference_digest     VARCHAR(32),
    resolution           VARCHAR(12) NOT NULL DEFAULT '',
    repeat               BOOLEAN NOT NULL DEFAULT FALSE,
    duplicate_in_request BOOLEAN NOT NULL DEFAULT FALSE,
    est_status           VARCHAR(12) NOT NULL DEFAULT 'unavailable',
    est_tokens           BIGINT,
    est_method           VARCHAR(48),
    est_reason           VARCHAR(32),
    registry_version     VARCHAR(24) NOT NULL DEFAULT '',
    limitation           VARCHAR(32)
);
ALTER TABLE cc_attachment_events ADD COLUMN IF NOT EXISTS event_id UUID;
CREATE UNIQUE INDEX IF NOT EXISTS idx_attachment_events_event ON cc_attachment_events(event_id);
CREATE INDEX IF NOT EXISTS idx_attachment_events_created ON cc_attachment_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_attachment_events_run ON cc_attachment_events(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_attachment_events_attachment ON cc_attachment_events(attachment_id);

-- quality-ab:begin
-- Compression-quality A/B harness (docs/superpowers/plans/2026-11-04-compression-quality-ab-harness.md). Its own
-- tables: harness rows are never written to cc_cbe_evaluations / cc_llm_usage, so production aggregates cannot see them.
-- Goldens are append-only: a changed task is a new task_id.
CREATE TABLE IF NOT EXISTS cc_quality_goldens (
    task_id       TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    size_tag      TEXT NOT NULL DEFAULT 'm',
    prompt_hash   TEXT NOT NULL,
    prompt_text   TEXT,
    check_def     JSONB,
    reference     TEXT,
    source        TEXT NOT NULL DEFAULT 'synthetic',
    version       INTEGER NOT NULL DEFAULT 1,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_quality_runs (
    run_id        TEXT PRIMARY KEY,
    run_kind      TEXT NOT NULL DEFAULT 'quality_harness',
    agent_id      TEXT NOT NULL DEFAULT 'qa-harness-run',
    model         TEXT NOT NULL,
    provider      TEXT NOT NULL,
    levels        TEXT NOT NULL,
    k             INTEGER NOT NULL DEFAULT 3,
    is_test       BOOLEAN NOT NULL DEFAULT TRUE,
    judge_model   TEXT,
    spend_cap_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    spend_usd     DOUBLE PRECISION NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'running',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at   TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS cc_quality_results (
    run_id        TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    level         TEXT NOT NULL,
    sample        INTEGER NOT NULL,
    answer        TEXT,
    score         DOUBLE PRECISION,
    detail        TEXT,
    tokens_in     INTEGER NOT NULL DEFAULT 0,
    tokens_out    INTEGER NOT NULL DEFAULT 0,
    cost_usd      DOUBLE PRECISION NOT NULL DEFAULT 0,
    latency_ms    DOUBLE PRECISION NOT NULL DEFAULT 0,
    passes        TEXT,
    cbe_overall   DOUBLE PRECISION,
    PRIMARY KEY (run_id, task_id, level, sample)
);
CREATE TABLE IF NOT EXISTS cc_quality_judgements (
    run_id         TEXT NOT NULL,
    task_id        TEXT NOT NULL,
    level          TEXT NOT NULL,
    sample         INTEGER NOT NULL,
    original_is_a  BOOLEAN NOT NULL,
    verdict        TEXT NOT NULL,
    reason         TEXT NOT NULL DEFAULT '',
    judge_model    TEXT NOT NULL,
    PRIMARY KEY (run_id, task_id, level, sample)
);
CREATE TABLE IF NOT EXISTS cc_quality_human_labels (
    run_id        TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    level         TEXT NOT NULL,
    sample        INTEGER NOT NULL DEFAULT 0,
    label         TEXT NOT NULL,
    labeller      TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (run_id, task_id, level, sample)
);
ALTER TABLE cc_quality_judgements ADD COLUMN IF NOT EXISTS cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0;
-- Goldens are append-only in the database too, not only in the loader: no row may be changed or removed (a changed
-- task is a new task_id) and the table cannot be truncated. To retire a set, drop the table deliberately.
CREATE OR REPLACE FUNCTION cc_quality_goldens_append_only() RETURNS trigger AS $fn$
BEGIN
    RAISE EXCEPTION 'cc_quality_goldens is append-only: add a new task_id instead of changing or deleting %', TG_OP
        USING ERRCODE = 'restrict_violation';
END
$fn$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS cc_quality_goldens_no_change ON cc_quality_goldens;
CREATE TRIGGER cc_quality_goldens_no_change BEFORE UPDATE OR DELETE ON cc_quality_goldens
    FOR EACH ROW EXECUTE FUNCTION cc_quality_goldens_append_only();
DROP TRIGGER IF EXISTS cc_quality_goldens_no_truncate ON cc_quality_goldens;
CREATE TRIGGER cc_quality_goldens_no_truncate BEFORE TRUNCATE ON cc_quality_goldens
    FOR EACH STATEMENT EXECUTE FUNCTION cc_quality_goldens_append_only();
-- quality-ab:end
-- Anomaly detector storage (incidents, I-3): detections, grouped incidents, their append-only events and links.
CREATE TABLE IF NOT EXISTS cc_anomalies (
    id            BIGSERIAL PRIMARY KEY,
    workspace_id  TEXT NOT NULL DEFAULT 'ws_default',
    series        TEXT NOT NULL,
    scope_key     TEXT NOT NULL DEFAULT '',
    window_start  TIMESTAMPTZ NOT NULL,
    window_end    TIMESTAMPTZ NOT NULL,
    observed      DOUBLE PRECISION NOT NULL,
    baseline      DOUBLE PRECISION NOT NULL,
    mad           DOUBLE PRECISION NOT NULL DEFAULT 0,
    robust_z      DOUBLE PRECISION NOT NULL,
    state         TEXT NOT NULL DEFAULT 'attached',
    incident_id   BIGINT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, series, scope_key, window_start)
);
CREATE INDEX IF NOT EXISTS idx_anomalies_recent ON cc_anomalies(workspace_id, window_start DESC);
CREATE INDEX IF NOT EXISTS idx_anomalies_incident ON cc_anomalies(incident_id);
CREATE INDEX IF NOT EXISTS idx_anomalies_created ON cc_anomalies(created_at);
CREATE TABLE IF NOT EXISTS cc_incidents (
    id             BIGSERIAL PRIMARY KEY,
    workspace_id   TEXT NOT NULL DEFAULT 'ws_default',
    title          TEXT NOT NULL,
    severity       TEXT NOT NULL DEFAULT 'suspected',
    status         TEXT NOT NULL DEFAULT 'open',
    owner          TEXT NOT NULL DEFAULT '',
    namespace_id   TEXT NOT NULL DEFAULT '',
    signature      TEXT NOT NULL,
    series         TEXT NOT NULL DEFAULT '',
    scope_key      TEXT NOT NULL DEFAULT '',
    first_seen     TIMESTAMPTZ NOT NULL,
    last_seen      TIMESTAMPTZ NOT NULL,
    anomaly_count  INTEGER NOT NULL DEFAULT 1,
    auto_resolved  BOOLEAN NOT NULL DEFAULT FALSE,
    acknowledged_by TEXT NOT NULL DEFAULT '',
    acknowledged_at TIMESTAMPTZ,
    resolved_by    TEXT NOT NULL DEFAULT '',
    resolved_at    TIMESTAMPTZ,
    summary_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_incidents_one_open ON cc_incidents(workspace_id, signature) WHERE status <> 'resolved';
CREATE INDEX IF NOT EXISTS idx_incidents_list ON cc_incidents(workspace_id, status, last_seen DESC);
CREATE INDEX IF NOT EXISTS idx_incidents_last_seen ON cc_incidents(last_seen);
CREATE TABLE IF NOT EXISTS cc_incident_events (
    id            BIGSERIAL PRIMARY KEY,
    workspace_id  TEXT NOT NULL DEFAULT 'ws_default',
    incident_id   BIGINT NOT NULL,
    at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    kind          TEXT NOT NULL,
    actor         TEXT NOT NULL DEFAULT 'system',
    detail        JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_incident_events_incident ON cc_incident_events(incident_id, at);
CREATE INDEX IF NOT EXISTS idx_incident_events_at ON cc_incident_events(at);
CREATE TABLE IF NOT EXISTS cc_incident_links (
    workspace_id  TEXT NOT NULL DEFAULT 'ws_default',
    incident_id   BIGINT NOT NULL,
    run_id        UUID NOT NULL,
    event_ref     TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (incident_id, run_id, event_ref)
);
CREATE INDEX IF NOT EXISTS idx_incident_links_run ON cc_incident_links(run_id);
CREATE INDEX IF NOT EXISTS idx_incident_links_created ON cc_incident_links(created_at);
-- The event log is the audit of an incident: rows are added, never changed (retention may delete old ones).
CREATE OR REPLACE FUNCTION cc_incident_events_no_update() RETURNS trigger AS $fn$
BEGIN
    RAISE EXCEPTION 'cc_incident_events is append-only' USING ERRCODE = 'insufficient_privilege';
END
$fn$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS cc_incident_events_append_only ON cc_incident_events;
CREATE TRIGGER cc_incident_events_append_only BEFORE UPDATE ON cc_incident_events
    FOR EACH ROW EXECUTE FUNCTION cc_incident_events_no_update();
-- Expectations (incidents I-5): rules the detector reads before it opens an incident. Rows are never deleted by the
-- product (revoking sets revoked_at); every create, edit and revoke is also audited. Numbers, times, codes, a reason.
CREATE TABLE IF NOT EXISTS cc_run_expectations (
    id             BIGSERIAL PRIMARY KEY,
    workspace_id   TEXT NOT NULL DEFAULT 'ws_default',
    series         TEXT NOT NULL,
    scope_key      TEXT NOT NULL DEFAULT '',
    side           TEXT NOT NULL,
    limit_value    DOUBLE PRECISION NOT NULL,
    baseline       DOUBLE PRECISION NOT NULL DEFAULT 0,
    cap_factor     DOUBLE PRECISION NOT NULL DEFAULT 1.5,
    cap_mode       TEXT NOT NULL DEFAULT 'observed',
    window_json    JSONB,
    reason         TEXT NOT NULL,
    incident_id    BIGINT,
    created_by     TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    effective_from TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at     TIMESTAMPTZ NOT NULL,
    edited_by      TEXT NOT NULL DEFAULT '',
    edited_at      TIMESTAMPTZ,
    revoked_by     TEXT NOT NULL DEFAULT '',
    revoked_at     TIMESTAMPTZ,
    revoke_reason  TEXT NOT NULL DEFAULT '',
    matched_count  INTEGER NOT NULL DEFAULT 0,
    last_matched_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_run_expectations_live ON cc_run_expectations(workspace_id, series, scope_key) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_run_expectations_expires ON cc_run_expectations(expires_at);
ALTER TABLE cc_anomalies ADD COLUMN IF NOT EXISTS suppressed_by BIGINT;
ALTER TABLE cc_anomalies ADD COLUMN IF NOT EXISTS exceeds_by BIGINT;
ALTER TABLE cc_anomalies ADD COLUMN IF NOT EXISTS run_id UUID;
CREATE INDEX IF NOT EXISTS idx_anomalies_suppressed ON cc_anomalies(suppressed_by) WHERE suppressed_by IS NOT NULL;
ALTER TABLE cc_incidents ADD COLUMN IF NOT EXISTS owner_type TEXT;
ALTER TABLE cc_incidents ADD COLUMN IF NOT EXISTS owner_id TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_incident_events_one_escalation ON cc_incident_events(incident_id) WHERE kind = 'escalation';
-- Compression shadow (decision D19, docs/superpowers/plans/2026-11-05-compression-shadow.md): what a technique WOULD
-- have saved on live traffic per content sub-kind, content-free hourly aggregates written additively by every proxy
-- replica. cache_state: warm | cold | unknown at the request. usd_save_micro is signed (a cut inside a warm cached
-- prefix can cost more than it saves). recall_b0..b9 count the query-term recall proxy by tenth. Pseudo sub_kind '_all'
-- carries the per-request counters (_requests, _skipped_*, _error_*); technique '_seen' carries every block. Counts only.
CREATE TABLE IF NOT EXISTS cc_compression_shadow (
    workspace_id          VARCHAR(48) NOT NULL DEFAULT '',
    hour                  TIMESTAMPTZ NOT NULL,
    sub_kind              VARCHAR(24) NOT NULL,
    technique             VARCHAR(24) NOT NULL,
    cache_state           VARCHAR(8) NOT NULL DEFAULT 'unknown',
    blocks                BIGINT NOT NULL DEFAULT 0,
    blocks_saved          BIGINT NOT NULL DEFAULT 0,
    bytes_in              BIGINT NOT NULL DEFAULT 0,
    bytes_save            BIGINT NOT NULL DEFAULT 0,
    tokens_in             BIGINT NOT NULL DEFAULT 0,
    tokens_save           BIGINT NOT NULL DEFAULT 0,
    rewrite_prefix_tokens BIGINT NOT NULL DEFAULT 0,
    usd_save_micro        BIGINT NOT NULL DEFAULT 0,
    recall_sum_milli      BIGINT NOT NULL DEFAULT 0,
    recall_n              BIGINT NOT NULL DEFAULT 0,
    recall_lt80           BIGINT NOT NULL DEFAULT 0,
    recall_b0 BIGINT NOT NULL DEFAULT 0, recall_b1 BIGINT NOT NULL DEFAULT 0, recall_b2 BIGINT NOT NULL DEFAULT 0,
    recall_b3 BIGINT NOT NULL DEFAULT 0, recall_b4 BIGINT NOT NULL DEFAULT 0, recall_b5 BIGINT NOT NULL DEFAULT 0,
    recall_b6 BIGINT NOT NULL DEFAULT 0, recall_b7 BIGINT NOT NULL DEFAULT 0, recall_b8 BIGINT NOT NULL DEFAULT 0,
    recall_b9 BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (workspace_id, hour, sub_kind, technique, cache_state)
);
CREATE INDEX IF NOT EXISTS idx_compression_shadow_hour ON cc_compression_shadow(hour DESC);

-- Findings workflow state (docs/findings-state.md): the team's ack / snooze / fix / dismiss of a Needs-attention
-- finding, per workspace, keyed by detector:entity. Additive; the Rust core (cc_analytics::findings) decides every
-- transition. evidence is an opaque hash/counts text (<= 256 bytes), never content. version: optimistic concurrency.
CREATE TABLE IF NOT EXISTS cc_finding_state (
    workspace_id  TEXT NOT NULL,
    finding_key   TEXT NOT NULL CHECK (char_length(finding_key) <= 256),
    status        TEXT NOT NULL DEFAULT 'open',
    owner         TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    snooze_until  TIMESTAMPTZ,
    evidence      TEXT NOT NULL DEFAULT '',
    updated_by    TEXT NOT NULL DEFAULT '',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    version       INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (workspace_id, finding_key)
);
-- Append-only trail of every accepted change (the dashboard audit log gets a row too, written first).
CREATE TABLE IF NOT EXISTS cc_finding_audit (
    id           BIGSERIAL PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    finding_key  TEXT NOT NULL,
    action       TEXT NOT NULL,
    from_status  TEXT,
    to_status    TEXT,
    actor        TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    evidence     TEXT NOT NULL DEFAULT '',
    at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_finding_audit_key ON cc_finding_audit(workspace_id, finding_key, id);

-- Action Center (docs/superpowers/specs/2026-11-29-action-center.md): the state of an action, per workspace. Actions
-- themselves are computed from the existing producers; only what people did with them is stored, under the action's
-- stable key (`kind:discriminator`). Every decision (is the step legal, when does a snooze end, when may it be verified)
-- is the Rust core's (cc_analytics::actions); no content, only keys, a short reason and times.
CREATE TABLE IF NOT EXISTS cc_action_state (
    workspace_id  TEXT NOT NULL,
    action_key    TEXT NOT NULL CHECK (char_length(action_key) <= 256),
    kind          TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'open',
    owner         TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    snooze_until  TIMESTAMPTZ,
    escalated_to  TEXT NOT NULL DEFAULT '',
    accepted_at   TIMESTAMPTZ,
    done_at       TIMESTAMPTZ,
    verified_at   TIMESTAMPTZ,
    realised_usd  NUMERIC(14,6),
    updated_by    TEXT NOT NULL DEFAULT '',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    version       INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (workspace_id, action_key)
);
CREATE INDEX IF NOT EXISTS idx_action_state_kind ON cc_action_state(workspace_id, kind, status);
-- The verify metric recorded when the action was marked done (the 7-day check compares against it).
ALTER TABLE cc_action_state ADD COLUMN IF NOT EXISTS baseline_value DOUBLE PRECISION;

-- Preview before acting (cc_analytics::preview): every preview of an action's fix is kept with the action so the predicted
-- saving and, after the fix is applied, the measured one sit side by side. The result is what Rust returned (ids, counts and
-- dollars, no content). measured_* stay NULL until a later slice (pilot / verification) fills them.
CREATE TABLE IF NOT EXISTS cc_action_previews (
    id                      BIGSERIAL PRIMARY KEY,
    workspace_id            TEXT NOT NULL,
    action_key              TEXT NOT NULL CHECK (char_length(action_key) <= 256),
    fix                     TEXT NOT NULL DEFAULT '',
    window_days             INTEGER NOT NULL DEFAULT 7,
    scope                   TEXT NOT NULL DEFAULT 'workspace',
    state                   TEXT NOT NULL DEFAULT '',
    requests_in_scope       INTEGER NOT NULL DEFAULT 0,
    replayed                INTEGER NOT NULL DEFAULT 0,
    predicted_low_usd_week  NUMERIC(14,6),
    predicted_high_usd_week NUMERIC(14,6),
    confidence              NUMERIC(4,3),
    result                  JSONB NOT NULL DEFAULT '{}',
    created_by              TEXT NOT NULL DEFAULT '',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE cc_action_previews ADD COLUMN IF NOT EXISTS measured_usd_per_week NUMERIC(14,6);
ALTER TABLE cc_action_previews ADD COLUMN IF NOT EXISTS measured_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_action_previews_key ON cc_action_previews(workspace_id, action_key, created_at DESC);

-- What the Action cards keep beyond the state (docs/api/actions.md): the verify figure when the action was first seen (the
-- "from" of "from 57% to under 5%") and the pilot of the fix (scope, days, promote, apply to the parent level). Every decision
-- is the Rust core's (cc_analytics::action_meta); no content, only keys, a scope name and times.
CREATE TABLE IF NOT EXISTS cc_action_meta (
    workspace_id   TEXT NOT NULL,
    action_key     TEXT NOT NULL CHECK (char_length(action_key) <= 256),
    verify_from    DOUBLE PRECISION,
    pilot_status   TEXT NOT NULL DEFAULT 'none',
    pilot_scope    TEXT NOT NULL DEFAULT '',
    pilot_days     INTEGER NOT NULL DEFAULT 0,
    pilot_started  TIMESTAMPTZ,
    pilot_ends     TIMESTAMPTZ,
    promoted_at    TIMESTAMPTZ,
    applied_at     TIMESTAMPTZ,
    applied_scope  TEXT NOT NULL DEFAULT '',
    pilot_version  INTEGER NOT NULL DEFAULT 0,
    updated_by     TEXT NOT NULL DEFAULT '',
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, action_key)
);

-- BEGIN trace rollup (dashboard/rollup.py applies this block too; kept identical, a test checks it)
-- Hourly rollup of cc_trace_steps for the dashboard's heavy reads. Additive and rebuildable from the raw rows
-- (`context-compiler db rollup-backfill`). A request is counted in the hour of its FIRST step, so distinct request
-- counts add across hours; the forward and timing tables are bucketed by the hour of the step itself. Install-wide
-- aggregates (no tenant column): classified `platform` in rls.TENANCY, read only through the system connection.
CREATE TABLE IF NOT EXISTS cc_trace_rollup_state (
    name TEXT PRIMARY KEY,
    at   TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS cc_trace_rollup_requests (
    hour TIMESTAMPTZ PRIMARY KEY,
    requests BIGINT NOT NULL,
    error_requests BIGINT NOT NULL,
    unattributed_requests BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS cc_trace_rollup_stage (
    hour TIMESTAMPTZ NOT NULL,
    component VARCHAR(32) NOT NULL,
    requests BIGINT NOT NULL,
    fired BIGINT NOT NULL,
    tokens_before BIGINT NOT NULL,
    tokens_after BIGINT NOT NULL,
    usd DOUBLE PRECISION NOT NULL,
    acted BIGINT NOT NULL,
    errors BIGINT NOT NULL,
    PRIMARY KEY (hour, component)
);
CREATE TABLE IF NOT EXISTS cc_trace_rollup_action (
    hour TIMESTAMPTZ NOT NULL,
    component VARCHAR(32) NOT NULL,
    action VARCHAR(12) NOT NULL,
    requests BIGINT NOT NULL,
    PRIMARY KEY (hour, component, action)
);
CREATE TABLE IF NOT EXISTS cc_trace_rollup_decision (
    hour TIMESTAMPTZ NOT NULL,
    component VARCHAR(32) NOT NULL,
    action VARCHAR(12) NOT NULL,
    grp TEXT NOT NULL,
    text TEXT NOT NULL,
    requests BIGINT NOT NULL,
    PRIMARY KEY (hour, component, action, grp)
);
CREATE TABLE IF NOT EXISTS cc_trace_rollup_substage (
    hour TIMESTAMPTZ NOT NULL,
    stage TEXT NOT NULL,
    state TEXT NOT NULL,
    grp TEXT NOT NULL,
    note TEXT,
    requests BIGINT NOT NULL,
    PRIMARY KEY (hour, stage, state, grp)
);
CREATE TABLE IF NOT EXISTS cc_trace_rollup_saved (
    hour TIMESTAMPTZ NOT NULL,
    bucket_hour TIMESTAMPTZ NOT NULL,
    agent_id VARCHAR(255) NOT NULL,
    requests BIGINT NOT NULL,
    saved BIGINT NOT NULL,
    usd DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (hour, bucket_hour, agent_id)
);
CREATE TABLE IF NOT EXISTS cc_trace_rollup_forward (
    hour TIMESTAMPTZ NOT NULL,
    status INTEGER NOT NULL,
    action VARCHAR(12) NOT NULL,
    requests BIGINT NOT NULL,
    PRIMARY KEY (hour, status, action)
);
CREATE TABLE IF NOT EXISTS cc_trace_rollup_forward_hour (
    hour TIMESTAMPTZ PRIMARY KEY,
    requests BIGINT NOT NULL,
    failed BIGINT NOT NULL,
    rate_limited BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS cc_trace_rollup_facts (
    hour TIMESTAMPTZ PRIMARY KEY,
    sent BIGINT NOT NULL,
    warned BIGINT NOT NULL,
    blocked BIGINT NOT NULL,
    errors BIGINT NOT NULL,
    comp_tokens BIGINT NOT NULL,
    comp_usd DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS cc_trace_rollup_timing (
    hour TIMESTAMPTZ PRIMARY KEY,
    steps BIGINT NOT NULL,
    pre_hist JSONB NOT NULL,
    upstream_hist JSONB NOT NULL
);
-- END trace rollup

-- Page-view counter (page_views.py, page-consolidation plan section 9): counts of route patterns per day, nothing else.
-- The setting is off by default; no user, session, address, run id or content is stored.
CREATE TABLE IF NOT EXISTS cc_page_views (
    org_id  VARCHAR(48) NOT NULL DEFAULT 'org_default',
    page_id VARCHAR(64) NOT NULL,
    day     DATE NOT NULL,
    count   INT NOT NULL DEFAULT 0,
    PRIMARY KEY (org_id, page_id, day)
);
CREATE INDEX IF NOT EXISTS idx_page_views_day ON cc_page_views(day);
CREATE TABLE IF NOT EXISTS cc_usage_settings (
    org_id     VARCHAR(48) PRIMARY KEY,
    page_views BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by VARCHAR(255) NOT NULL DEFAULT 'system'
);

-- Plan snapshots (docs/superpowers/plans/2026-11-07-agent-planning-and-prompt-effectiveness.md, Decision 14): the
-- structure of a plan tool call (TodoWrite, ExitPlanMode, update_plan) and nothing else. Counts and fixed status codes
-- (0 pending, 1 in_progress, 2 completed, 3 other); no title, step text or plan text, ever.
CREATE TABLE IF NOT EXISTS cc_plan_snapshots (
    id          BIGSERIAL PRIMARY KEY,
    run_id      UUID NOT NULL,
    span_id     UUID,
    turn_seq    INTEGER,
    tool        VARCHAR(24) NOT NULL,
    kind        VARCHAR(12) NOT NULL,
    items       SMALLINT,
    pending     SMALLINT,
    in_progress SMALLINT,
    completed   SMALLINT,
    other       SMALLINT,
    statuses    SMALLINT[],
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_plan_snapshots_run ON cc_plan_snapshots(run_id, created_at);

-- eval:begin
-- Outcome evaluation (docs/superpowers/plans/2026-11-07-outcome-evaluation.md). Additive: nothing here alters an
-- existing table. Rows carry workspace_id. Dataset items are the user's own goldens; outputs and judge reasons are
-- content and are stored only as the workspace's privacy mode allows (NULL in Sealed). A score row cannot be written
-- without the judge, rubric, dataset and cost fields that make it interpretable.
CREATE TABLE IF NOT EXISTS cc_eval_datasets (
    workspace_id TEXT NOT NULL DEFAULT 'default',
    name         TEXT NOT NULL,
    version      TEXT NOT NULL,
    set_hash     TEXT NOT NULL,
    item_count   INTEGER NOT NULL DEFAULT 0,
    source       TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, name, version)
);
CREATE TABLE IF NOT EXISTS cc_eval_items (
    workspace_id    TEXT NOT NULL DEFAULT 'default',
    dataset_name    TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    item_id         TEXT NOT NULL,
    item            JSONB NOT NULL,
    PRIMARY KEY (workspace_id, dataset_name, dataset_version, item_id)
);
CREATE TABLE IF NOT EXISTS cc_eval_runs (
    run_id          TEXT PRIMARY KEY,
    workspace_id    TEXT NOT NULL DEFAULT 'default',
    dataset_name    TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    dataset_hash    TEXT NOT NULL,
    target_label    TEXT NOT NULL DEFAULT '',
    target_config   JSONB NOT NULL DEFAULT '{}',
    git_sha         TEXT NOT NULL DEFAULT '',
    judge_model     TEXT NOT NULL DEFAULT '',
    judge_provider  TEXT NOT NULL DEFAULT '',
    metrics         TEXT NOT NULL DEFAULT '',
    spend_cap_usd   DOUBLE PRECISION NOT NULL DEFAULT 0,
    spend_usd       DOUBLE PRECISION NOT NULL DEFAULT 0,
    unmetered_calls INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'running',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_eval_runs_ws ON cc_eval_runs(workspace_id, created_at DESC);
CREATE TABLE IF NOT EXISTS cc_eval_outputs (
    workspace_id TEXT NOT NULL DEFAULT 'default',
    run_id     TEXT NOT NULL,
    item_id    TEXT NOT NULL,
    output     TEXT,
    context    JSONB,
    tool_calls JSONB,
    steps      INTEGER,
    error      TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (run_id, item_id)
);
CREATE TABLE IF NOT EXISTS cc_eval_scores (
    workspace_id    TEXT NOT NULL DEFAULT 'default',
    run_id          TEXT NOT NULL,
    item_id         TEXT NOT NULL,
    metric          TEXT NOT NULL,
    score           DOUBLE PRECISION,
    pass            BOOLEAN,
    unscored        BOOLEAN NOT NULL DEFAULT FALSE,
    unscored_code   TEXT,
    reason          TEXT,
    judge_model     TEXT NOT NULL CHECK (judge_model <> ''),
    judge_provider  TEXT NOT NULL CHECK (judge_provider <> ''),
    rubric_id       TEXT NOT NULL CHECK (rubric_id <> ''),
    rubric_version  INTEGER NOT NULL,
    dataset_id      TEXT NOT NULL CHECK (dataset_id <> ''),
    dataset_version TEXT NOT NULL CHECK (dataset_version <> ''),
    cost_usd        DOUBLE PRECISION NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (run_id, item_id, metric)
);
-- Human labels for judged cells (Task 15/16): one label per (run, item, metric, labeller), with the judge's own label at
-- the time and the rubric version and judge model, so calibration is per (metric, rubric version, judge model).
CREATE TABLE IF NOT EXISTS cc_eval_labels (
    workspace_id    TEXT NOT NULL DEFAULT 'default',
    run_id          TEXT NOT NULL,
    item_id         TEXT NOT NULL,
    metric          TEXT NOT NULL,
    rubric_id       TEXT NOT NULL,
    rubric_version  INTEGER NOT NULL,
    judge_model     TEXT NOT NULL CHECK (judge_model <> ''),
    kind            TEXT NOT NULL CHECK (kind IN ('binary', 'ordinal')),
    judge_label     SMALLINT NOT NULL CHECK (judge_label BETWEEN 0 AND 5),
    human_label     SMALLINT NOT NULL CHECK (human_label BETWEEN 0 AND 5),
    labeller        TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, run_id, item_id, metric, labeller)
);
-- Databases created before workspace_id (or before the consistency check) migrate in place.
ALTER TABLE cc_eval_datasets ADD COLUMN IF NOT EXISTS workspace_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE cc_eval_items    ADD COLUMN IF NOT EXISTS workspace_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE cc_eval_runs     ADD COLUMN IF NOT EXISTS workspace_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE cc_eval_outputs  ADD COLUMN IF NOT EXISTS workspace_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE cc_eval_scores   ADD COLUMN IF NOT EXISTS workspace_id TEXT NOT NULL DEFAULT 'default';
-- Production scores (runs named prod-<date>) name the trace they judge and its client and agent.
ALTER TABLE cc_eval_scores   ADD COLUMN IF NOT EXISTS trace_ref TEXT;
ALTER TABLE cc_eval_scores   ADD COLUMN IF NOT EXISTS client    TEXT NOT NULL DEFAULT '';
ALTER TABLE cc_eval_scores   ADD COLUMN IF NOT EXISTS agent     TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_eval_scores_prod ON cc_eval_scores(client, agent, metric, created_at DESC) WHERE trace_ref IS NOT NULL;
-- A cell is unscored exactly when it has no score.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_eval_scores_unscored_matches'
                   AND conrelid = 'cc_eval_scores'::regclass) THEN
        ALTER TABLE cc_eval_scores DROP CONSTRAINT IF EXISTS cc_eval_scores_check;
        -- rows written under the looser check: a cell with no score IS unscored (repair, never fail the migration)
        UPDATE cc_eval_scores SET unscored = TRUE WHERE score IS NULL AND NOT unscored;
        ALTER TABLE cc_eval_scores ADD CONSTRAINT cc_eval_scores_unscored_matches CHECK (unscored = (score IS NULL));
    END IF;
END $$;
-- Ownership is explicit; legacy rows stay Unassigned. Names and hashes never imply ownership.
ALTER TABLE cc_eval_datasets ADD COLUMN IF NOT EXISTS namespace_id TEXT NOT NULL DEFAULT 'ns_unassigned';
ALTER TABLE cc_eval_runs ADD COLUMN IF NOT EXISTS namespace_id TEXT NOT NULL DEFAULT 'ns_unassigned';
CREATE INDEX IF NOT EXISTS idx_eval_dataset_namespace ON cc_eval_datasets(workspace_id, namespace_id);
CREATE INDEX IF NOT EXISTS idx_eval_run_namespace ON cc_eval_runs(workspace_id, namespace_id);
-- Baseline pinning (evaluation v2, E6): the run a candidate is gated against, per dataset and target name.
CREATE TABLE IF NOT EXISTS cc_eval_baselines (
    workspace_id TEXT NOT NULL DEFAULT 'default',
    dataset_name TEXT NOT NULL,
    target       TEXT NOT NULL DEFAULT 'default',
    run_id       TEXT NOT NULL,
    dataset_hash TEXT NOT NULL,
    pinned_by    TEXT NOT NULL DEFAULT '',
    pinned_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, dataset_name, target)
);
-- E3 datasets and human review (docs/superpowers/plans/2026-11-18-evaluation-v2.md). Additive only.
-- A person's one-line reason for a label (free text, secrets replaced before it is stored).
ALTER TABLE cc_eval_labels ADD COLUMN IF NOT EXISTS reason TEXT;
-- Review state of a golden item, kept by dataset NAME and item id (a dataset version is content-derived, so the state
-- must not change it). Items of a dataset with no row here are approved goldens (an imported or hand-written set).
-- tier: metadata | content | synthetic. provenance: ids, counts, generator, model, seed, cost; never text.
CREATE TABLE IF NOT EXISTS cc_eval_item_reviews (
    workspace_id    TEXT NOT NULL DEFAULT 'default',
    dataset_name    TEXT NOT NULL,
    item_id         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'draft',
    tier            TEXT NOT NULL DEFAULT '',
    provenance      JSONB NOT NULL DEFAULT '{}',
    decided_by      TEXT NOT NULL DEFAULT '',
    decided_at      TIMESTAMPTZ,
    decision_reason TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, dataset_name, item_id)
);
CREATE TABLE IF NOT EXISTS cc_eval_dataset_settings (
    workspace_id TEXT NOT NULL DEFAULT 'default',
    dataset_name TEXT NOT NULL,
    double_label BOOLEAN NOT NULL DEFAULT FALSE,
    updated_by   TEXT NOT NULL DEFAULT '',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, dataset_name)
);
-- Review work in progress: a reviewer holds an item for 15 minutes (state claimed), an admin can assign it to a reviewer
-- (state assigned, no expiry), a reviewer can skip it with a reason (state skipped). target: the golden item id, or
-- run_id|item_id|metric for a label. mode: golden | label.
CREATE TABLE IF NOT EXISTS cc_eval_review_claims (
    workspace_id TEXT NOT NULL DEFAULT 'default',
    mode         TEXT NOT NULL,
    target       TEXT NOT NULL,
    reviewer     TEXT NOT NULL,
    state        TEXT NOT NULL,
    reason       TEXT NOT NULL DEFAULT '',
    expires_at   TIMESTAMPTZ,
    assigned_by  TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, mode, target, reviewer)
);
-- eval:end
-- Stuck agents and tool calls (docs/stuck-alerts.md): rule-based alert episodes raised by the dashboard's periodic
-- check (stuck_alerts.py, detection in cc_analytics::stuck). One row per episode, keyed by detector, subject and quiet
-- start (dedup_key): raised once, its age updated while it lasts, resolved on new activity, the run's end or the
-- reaper. Ids, a validated tool name and agent type label only; no title, prompt or command text.
CREATE TABLE IF NOT EXISTS cc_stuck_alerts (
    id             BIGSERIAL PRIMARY KEY,
    dedup_key      VARCHAR(200) NOT NULL UNIQUE,
    workspace_id   VARCHAR(48) NOT NULL DEFAULT 'ws_default',
    detector       VARCHAR(8) NOT NULL,
    root_run_id    UUID NOT NULL,
    run_id         UUID,
    span_id        UUID,
    tool           VARCHAR(64),
    agent_type     VARCHAR(64),
    client         VARCHAR(32) NOT NULL DEFAULT '',
    quiet_since    TIMESTAMPTZ NOT NULL,
    raised_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    age_s          INTEGER NOT NULL DEFAULT 0,
    threshold_min  SMALLINT NOT NULL,
    severity       VARCHAR(8) NOT NULL DEFAULT 'warn',
    resolved_at    TIMESTAMPTZ,
    resolve_reason VARCHAR(12),
    quiet_s        INTEGER,
    notified_at    TIMESTAMPTZ,
    notify_outcome VARCHAR(32),
    notify_attempts SMALLINT NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_stuck_alerts_open ON cc_stuck_alerts(workspace_id) WHERE resolved_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_stuck_alerts_raised ON cc_stuck_alerts(workspace_id, raised_at DESC);
-- A workspace's stuck-alert override (a JSON settings object that may only tighten the install defaults).
-- Per-workspace settings (JSONB keyed by feature; `telemetry_schema` holds the telemetry rules profile).
CREATE TABLE IF NOT EXISTS cc_workspace_settings (
    workspace_id VARCHAR(48) PRIMARY KEY,
    settings     JSONB NOT NULL DEFAULT '{}',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   VARCHAR(255) NOT NULL DEFAULT 'system'
);
-- Response ladder by agent criticality (response_ladder.py; Rust: cc_baseline::ladder). One row per (org, scope):
-- scope 'org' is the organization's sparse override, any other scope is a workspace id. `version` is what a save quotes.
CREATE TABLE IF NOT EXISTS cc_response_ladder (
    org_id     VARCHAR(64) NOT NULL,
    scope      VARCHAR(64) NOT NULL,
    config     JSONB NOT NULL DEFAULT '{}',
    version    INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by VARCHAR(255) NOT NULL DEFAULT 'system',
    PRIMARY KEY (org_id, scope)
);
-- Privacy-setting changes: who, when, and the SHA-256 of the profile before and after (never the profile itself).
CREATE TABLE IF NOT EXISTS cc_privacy_audit (
    id            BIGSERIAL PRIMARY KEY,
    workspace_id  VARCHAR(48) NOT NULL,
    ts            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor         VARCHAR(255) NOT NULL,
    kind          VARCHAR(32) NOT NULL,
    before_digest CHAR(64) NOT NULL,
    after_digest  CHAR(64) NOT NULL
);
ALTER TABLE cc_privacy_audit ADD COLUMN IF NOT EXISTS mode_after VARCHAR(32);
CREATE INDEX IF NOT EXISTS idx_privacy_audit_ws ON cc_privacy_audit(workspace_id, ts);
-- Re-identification under dual control (telemetry stage 2, decision 8; privacy_custody.py): a request names a
-- pseudonym and a reason; two distinct custodians (neither the requester) approve; one release returns the sealed
-- copies. Pseudonyms, ids and actor names only: never a raw principal or a sealed token.
CREATE TABLE IF NOT EXISTS cc_reident_requests (
    id                UUID PRIMARY KEY,
    workspace_id      VARCHAR(48) NOT NULL,
    requested_by      VARCHAR(255) NOT NULL,
    reason            TEXT NOT NULL,
    subject_pseudonym VARCHAR(64) NOT NULL,
    status            VARCHAR(16) NOT NULL
                      CONSTRAINT cc_reident_requests_status_ck
                      CHECK (status IN ('requested', 'approved', 'released', 'expired')),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at        TIMESTAMPTZ NOT NULL,
    released_at       TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_reident_requests_ws ON cc_reident_requests(workspace_id, created_at);
-- idempotent for a table created before the check and NOT NULL existed
ALTER TABLE cc_reident_requests ALTER COLUMN created_at SET NOT NULL;
ALTER TABLE cc_reident_requests DROP CONSTRAINT IF EXISTS cc_reident_requests_status_ck;
ALTER TABLE cc_reident_requests ADD CONSTRAINT cc_reident_requests_status_ck
    CHECK (status IN ('requested', 'approved', 'released', 'expired'));
-- workspace_id (beyond the brief's columns) so the row is tenant-scoped (rls `direct`) and erased by workspace.
CREATE TABLE IF NOT EXISTS cc_reident_approvals (
    request_id   UUID NOT NULL,
    approver     VARCHAR(255) NOT NULL,
    workspace_id VARCHAR(48) NOT NULL,
    ts           TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (request_id, approver)
);
CREATE TABLE IF NOT EXISTS cc_stuck_settings (
    workspace_id VARCHAR(48) PRIMARY KEY,
    settings     JSONB NOT NULL DEFAULT '{}',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   VARCHAR(255) NOT NULL DEFAULT 'system'
);
-- Run-state facts reported by an embedded host or SDK (ops slice O4, kind `run_state` of the embedded records route):
-- activity/wait start and end, progress, terminal, and the latest heartbeat (seq 0, upserted, never one row per beat).
-- Ids, enums and times only: no content. Proxy facts stay in their own rows (cc_spans, cc_llm_usage).
CREATE TABLE IF NOT EXISTS cc_run_events (
    workspace_id VARCHAR(48) NOT NULL DEFAULT 'ws_default',
    run_id       UUID NOT NULL,
    source       VARCHAR(16) NOT NULL,
    epoch        VARCHAR(128) NOT NULL DEFAULT '',
    seq          BIGINT NOT NULL,
    ts           TIMESTAMPTZ NOT NULL,
    kind         VARCHAR(16) NOT NULL,
    basis        VARCHAR(8) NOT NULL,
    fact         JSONB NOT NULL CHECK (octet_length(fact::text) <= 2048),
    received_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, run_id, source, epoch, seq)
);
CREATE INDEX IF NOT EXISTS idx_run_events_run ON cc_run_events(run_id, ts);
CREATE INDEX IF NOT EXISTS idx_run_events_recent ON cc_run_events(workspace_id, received_at DESC);

-- Execution lifecycle events (embedded `exec` record kind): one append-only row per stable event_id, folded into the
-- execution tree by the Rust reducer when read. Ids, enums, counts and short labels only, never content. The primary
-- key is workspace-scoped, so two workspaces can use the same exec_id and event_id values without meeting.
CREATE TABLE IF NOT EXISTS cc_exec_events (
    workspace_id   VARCHAR(48) NOT NULL DEFAULT 'ws_default',
    event_id       VARCHAR(128) NOT NULL,
    run_id         UUID NOT NULL,
    exec_id        VARCHAR(128) NOT NULL,
    parent_exec_id VARCHAR(128),
    type           VARCHAR(16) NOT NULL,
    phase          VARCHAR(16) NOT NULL,
    label          VARCHAR(128),
    op_id          VARCHAR(128),
    attempt        INTEGER,
    ts             TIMESTAMPTZ NOT NULL,
    links          TEXT[] NOT NULL DEFAULT '{}',
    fact           JSONB NOT NULL CHECK (octet_length(fact::text) <= 2048),
    received_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_exec_events_run ON cc_exec_events(workspace_id, run_id, ts);

-- Context units per request (workbench M2a): keyed fingerprints, token estimates and actions, never text.
CREATE TABLE IF NOT EXISTS cc_context_manifest (
    request_id      UUID PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    workspace_id    VARCHAR(64) NOT NULL DEFAULT '',
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    run_id          UUID,
    keyed           BOOLEAN NOT NULL DEFAULT FALSE,
    response_ok     BOOLEAN,
    units           JSONB NOT NULL DEFAULT '[]',
    referenced      JSONB NOT NULL DEFAULT '[]',
    key_id          VARCHAR(8),
    truncated       BOOLEAN NOT NULL DEFAULT FALSE,
    dropped         INTEGER NOT NULL DEFAULT 0
);
ALTER TABLE cc_context_manifest ADD COLUMN IF NOT EXISTS dropped INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cc_context_manifest ADD COLUMN IF NOT EXISTS key_id VARCHAR(8);
ALTER TABLE cc_context_manifest ADD COLUMN IF NOT EXISTS truncated BOOLEAN NOT NULL DEFAULT FALSE;
CREATE INDEX IF NOT EXISTS idx_context_manifest_conv ON cc_context_manifest(conversation_id, created_at);
CREATE INDEX IF NOT EXISTS idx_context_manifest_run ON cc_context_manifest(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_context_manifest_previous ON cc_context_manifest(workspace_id, run_id, conversation_id, created_at);

-- Run interventions (ops slice O5): one row per action a person took on a run from the Runs operations queue (notify
-- the workspace owners, mark as expected), the dashboard audit row written first. Verdicts are computed when read
-- (cc_runstate::controls::verify), never stored as a guess. No content: ids, a short reason and an outcome code.
CREATE TABLE IF NOT EXISTS cc_interventions (
    id           BIGSERIAL PRIMARY KEY,
    workspace_id VARCHAR(48) NOT NULL DEFAULT 'ws_default',
    run_id       UUID NOT NULL,
    action       VARCHAR(24) NOT NULL,
    actor        VARCHAR(255) NOT NULL,
    reason       VARCHAR(200) NOT NULL DEFAULT '',
    expires_at   TIMESTAMPTZ,
    outcome      VARCHAR(32) NOT NULL DEFAULT 'recorded',
    at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    window_s     INTEGER NOT NULL DEFAULT 600,
    state_seen   VARCHAR(24) NOT NULL DEFAULT ''
);
ALTER TABLE cc_interventions ADD COLUMN IF NOT EXISTS state_seen VARCHAR(24) NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_interventions_run ON cc_interventions(workspace_id, run_id, at DESC);

-- workflow:begin
-- Immutable revision metadata is separate from deletable encrypted content.
CREATE TABLE IF NOT EXISTS cc_workflows (
    workspace_id VARCHAR(64) NOT NULL,
    workflow_id UUID NOT NULL,
    head_version UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, workflow_id)
);
CREATE TABLE IF NOT EXISTS cc_workflow_versions (
    workspace_id VARCHAR(64) NOT NULL,
    workflow_id UUID NOT NULL,
    version_id UUID NOT NULL,
    parent_version UUID,
    ordinal INTEGER NOT NULL,
    digest VARCHAR(64) NOT NULL,
    actor_ref VARCHAR(64) NOT NULL,
    message_count INTEGER NOT NULL,
    event_count INTEGER NOT NULL,
    captures_content BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, version_id),
    UNIQUE (workspace_id, workflow_id, ordinal),
    UNIQUE (workspace_id, workflow_id, version_id),
    FOREIGN KEY (workspace_id, workflow_id) REFERENCES cc_workflows(workspace_id, workflow_id),
    FOREIGN KEY (workspace_id, workflow_id, parent_version) REFERENCES cc_workflow_versions(workspace_id, workflow_id, version_id)
);
CREATE TABLE IF NOT EXISTS cc_workflow_artifacts (
    workspace_id VARCHAR(64) NOT NULL,
    workflow_id UUID NOT NULL,
    version_id UUID NOT NULL,
    ciphertext TEXT NOT NULL CHECK (ciphertext LIKE 'ccenc1:%' OR ciphertext LIKE 'ccenc2:%'),
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, version_id),
    FOREIGN KEY (workspace_id, workflow_id, version_id) REFERENCES cc_workflow_versions(workspace_id, workflow_id, version_id)
);
CREATE INDEX IF NOT EXISTS idx_workflow_artifact_expiry ON cc_workflow_artifacts(expires_at);
CREATE TABLE IF NOT EXISTS cc_workflow_reviews (
    workspace_id VARCHAR(64) NOT NULL,
    workflow_id UUID NOT NULL,
    version_id UUID NOT NULL,
    reviewer_ref VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, version_id),
    FOREIGN KEY (workspace_id, workflow_id, version_id) REFERENCES cc_workflow_versions(workspace_id, workflow_id, version_id)
);
CREATE TABLE IF NOT EXISTS cc_workflow_experiments (
    workspace_id VARCHAR(64) NOT NULL,
    workflow_id UUID NOT NULL,
    version_id UUID NOT NULL,
    experiment_id UUID NOT NULL,
    actor_ref VARCHAR(64) NOT NULL,
    ciphertext TEXT NOT NULL CHECK (ciphertext LIKE 'ccenc1:%' OR ciphertext LIKE 'ccenc2:%'),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, experiment_id),
    FOREIGN KEY (workspace_id, workflow_id, version_id) REFERENCES cc_workflow_versions(workspace_id, workflow_id, version_id)
);
-- Auto workflow capture (slice 1): additive record shape for captured and supplied revisions.
ALTER TABLE cc_workflow_versions ADD COLUMN IF NOT EXISTS origin VARCHAR(16) NOT NULL DEFAULT 'supplied';
ALTER TABLE cc_workflow_versions ADD COLUMN IF NOT EXISTS run_id VARCHAR(128);
ALTER TABLE cc_workflow_versions ADD COLUMN IF NOT EXISTS definition_fingerprint VARCHAR(64);
DO $$
BEGIN
    -- added once: a startup with the constraint present takes no exclusive lock and re-validates nothing
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_workflow_versions_origin_check'
                   AND conrelid = 'cc_workflow_versions'::regclass) THEN
        ALTER TABLE cc_workflow_versions ADD CONSTRAINT cc_workflow_versions_origin_check CHECK (origin IN ('captured','supplied'));
    END IF;
END $$;
-- Auto workflow capture (slice 3): the content-free definition record (part digests, per-tool digests keyed by a
-- name digest; no names, no content) so the dashboard can name what changed between two captured versions.
ALTER TABLE cc_workflow_versions ADD COLUMN IF NOT EXISTS definition_record JSONB;
CREATE INDEX IF NOT EXISTS idx_workflow_version_fingerprint ON cc_workflow_versions(workspace_id, definition_fingerprint);
-- Auto workflow capture (slice 2): each proxied run's link to the captured version it ran on (many runs, one
-- version). Ids only; expires with the metadata retention.
CREATE TABLE IF NOT EXISTS cc_workflow_run_links (
    workspace_id VARCHAR(64) NOT NULL,
    request_id VARCHAR(64) NOT NULL,
    run_id VARCHAR(128),
    workflow_id UUID NOT NULL,
    version_id UUID NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, request_id),
    FOREIGN KEY (workspace_id, workflow_id, version_id) REFERENCES cc_workflow_versions(workspace_id, workflow_id, version_id)
);
CREATE INDEX IF NOT EXISTS idx_workflow_run_link_version ON cc_workflow_run_links(workspace_id, version_id);
CREATE INDEX IF NOT EXISTS idx_workflow_run_link_run ON cc_workflow_run_links(workspace_id, run_id);
CREATE INDEX IF NOT EXISTS idx_workflow_run_link_expiry ON cc_workflow_run_links(expires_at);
-- Content-free run counts (Rust `run_counts`): message_count, messages by fixed role, turns, request/response bytes, complete.
ALTER TABLE cc_workflow_run_links ADD COLUMN IF NOT EXISTS counts JSONB;
-- Why content capture did not happen (fixed codes: content_cap_reached, capture_content_sealed, ...), per workspace.
CREATE TABLE IF NOT EXISTS cc_workflow_capture_notices (
    workspace_id VARCHAR(64) NOT NULL,
    code VARCHAR(48) NOT NULL,
    first_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    occurrences BIGINT NOT NULL DEFAULT 1,
    PRIMARY KEY (workspace_id, code)
);
-- Auto workflow capture (slice 4): approval only at promotion. One approval per version, bound to the version's
-- digest, naming a person (keyed actor ref) or the rule id, never both. Promotions point at that approval.
CREATE TABLE IF NOT EXISTS cc_workflow_approval_policy (
    workspace_id VARCHAR(64) PRIMARY KEY,
    policy VARCHAR(16) NOT NULL DEFAULT 'manual' CHECK (policy IN ('manual','rule')),
    updated_by_ref VARCHAR(64) NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_workflow_approvals (
    workspace_id VARCHAR(64) NOT NULL,
    workflow_id UUID NOT NULL,
    version_id UUID NOT NULL,
    digest VARCHAR(64) NOT NULL,
    approver_ref VARCHAR(64),
    rule_id VARCHAR(64),
    approved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, version_id),
    CHECK ((approver_ref IS NULL) <> (rule_id IS NULL)),
    FOREIGN KEY (workspace_id, workflow_id, version_id) REFERENCES cc_workflow_versions(workspace_id, workflow_id, version_id)
);
CREATE INDEX IF NOT EXISTS idx_workflow_approval_workflow ON cc_workflow_approvals(workspace_id, workflow_id, approved_at DESC);
CREATE TABLE IF NOT EXISTS cc_workflow_promotions (
    workspace_id VARCHAR(64) NOT NULL,
    workflow_id UUID NOT NULL,
    version_id UUID NOT NULL,
    target VARCHAR(24) NOT NULL CHECK (target IN ('regression_case','baseline','release_gate','production')),
    digest VARCHAR(64) NOT NULL,
    promoted_by_ref VARCHAR(64) NOT NULL,
    promoted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, version_id, target),
    FOREIGN KEY (workspace_id, version_id) REFERENCES cc_workflow_approvals(workspace_id, version_id)
);
-- The audit table as the base schema defines it (a no-op there); present so a workflow-only database can audit.
ALTER TABLE cc_workflow_promotions DROP CONSTRAINT IF EXISTS cc_workflow_promotions_target_check;
ALTER TABLE cc_workflow_promotions ADD CONSTRAINT cc_workflow_promotions_target_check
    CHECK (target IN ('regression_case','baseline','release_gate','production'));
CREATE TABLE IF NOT EXISTS cc_audit_log (
    id              BIGSERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    action          VARCHAR(50) NOT NULL,
    resource_id     VARCHAR(255),
    ip_address      VARCHAR(45),
    user_agent      VARCHAR(500),
    detail          TEXT,
    actor           VARCHAR(255) NOT NULL DEFAULT 'unknown'
);
CREATE OR REPLACE FUNCTION cc_workflow_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'immutable_workflow_record'; END $$;
CREATE OR REPLACE FUNCTION cc_workflow_rewrap_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (to_jsonb(NEW)-'ciphertext') = (to_jsonb(OLD)-'ciphertext')
       AND OLD.ciphertext LIKE 'ccenc2:%' AND NEW.ciphertext LIKE 'ccenc2:%'
       AND array_length(string_to_array(OLD.ciphertext, ':'),1)=5
       AND array_length(string_to_array(NEW.ciphertext, ':'),1)=5
       AND split_part(OLD.ciphertext, ':',5)=split_part(NEW.ciphertext, ':',5)
    THEN RETURN NEW; END IF;
    RAISE EXCEPTION 'immutable_workflow_record';
END $$;
DROP TRIGGER IF EXISTS cc_workflow_versions_immutable ON cc_workflow_versions;
CREATE TRIGGER cc_workflow_versions_immutable BEFORE UPDATE OR DELETE ON cc_workflow_versions FOR EACH ROW EXECUTE FUNCTION cc_workflow_immutable();
DROP TRIGGER IF EXISTS cc_workflow_reviews_immutable ON cc_workflow_reviews;
CREATE TRIGGER cc_workflow_reviews_immutable BEFORE UPDATE OR DELETE ON cc_workflow_reviews FOR EACH ROW EXECUTE FUNCTION cc_workflow_immutable();
DROP TRIGGER IF EXISTS cc_workflow_artifacts_immutable ON cc_workflow_artifacts;
CREATE TRIGGER cc_workflow_artifacts_immutable BEFORE UPDATE ON cc_workflow_artifacts FOR EACH ROW EXECUTE FUNCTION cc_workflow_rewrap_only();
DROP TRIGGER IF EXISTS cc_workflow_experiments_immutable ON cc_workflow_experiments;
DROP TRIGGER IF EXISTS cc_workflow_approvals_immutable ON cc_workflow_approvals;
CREATE TRIGGER cc_workflow_approvals_immutable BEFORE UPDATE OR DELETE ON cc_workflow_approvals FOR EACH ROW EXECUTE FUNCTION cc_workflow_immutable();
CREATE TRIGGER cc_workflow_experiments_immutable BEFORE UPDATE ON cc_workflow_experiments FOR EACH ROW EXECUTE FUNCTION cc_workflow_rewrap_only();
-- Encrypted, append-only assurance history, including explicitly retained replay transcripts and signed receipts.
CREATE TABLE IF NOT EXISTS cc_assurance_records (
    workspace_id VARCHAR(64) NOT NULL,
    kind VARCHAR(32) NOT NULL CHECK (kind IN ('peer','observer','replay_profile','replay_execution','production_observation','rollout','certificate','deployment','execution')),
    object_id UUID NOT NULL,
    record_id UUID NOT NULL,
    epoch BIGINT NOT NULL CHECK (epoch>0),
    revision VARCHAR(64) NOT NULL CHECK (revision ~ '^[0-9a-f]{64}$'),
    state VARCHAR(32) NOT NULL CHECK (state IN ('pending','approved','active','revoked','queued','running','complete','failed','planned','canary','rollback_required','rolled_back','certified','expired')),
    actor_ref VARCHAR(64) NOT NULL CHECK (actor_ref ~ '^[0-9a-f]{64}$'),
    ciphertext TEXT NOT NULL CHECK (ciphertext LIKE 'ccenc2:%'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ,
    PRIMARY KEY (workspace_id,record_id),
    UNIQUE (workspace_id,kind,object_id,epoch)
);
CREATE INDEX IF NOT EXISTS idx_assurance_records_object ON cc_assurance_records(workspace_id,kind,object_id,epoch DESC);
CREATE INDEX IF NOT EXISTS idx_assurance_records_expiry ON cc_assurance_records(expires_at) WHERE expires_at IS NOT NULL;
DROP TRIGGER IF EXISTS cc_assurance_records_rewrap ON cc_assurance_records;
CREATE TRIGGER cc_assurance_records_rewrap BEFORE UPDATE ON cc_assurance_records
    FOR EACH ROW EXECUTE FUNCTION cc_workflow_rewrap_only();
CREATE TABLE IF NOT EXISTS cc_assurance_nonces (
    workspace_id VARCHAR(64) NOT NULL,
    issuer_ref VARCHAR(64) NOT NULL CHECK (issuer_ref ~ '^[0-9a-f]{64}$'),
    purpose VARCHAR(32) NOT NULL CHECK (purpose IN ('peer_call','peer_reply','peer_agreement','production_outcome','replay_execution','deployment_observation','rollout_certificate')),
    nonce UUID NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id,issuer_ref,purpose,nonce)
);
CREATE INDEX IF NOT EXISTS idx_assurance_nonce_expiry ON cc_assurance_nonces(expires_at);
CREATE TABLE IF NOT EXISTS cc_peer_requests (
    workspace_id VARCHAR(64) NOT NULL,
    peer_id UUID NOT NULL,
    request_id UUID NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT NOW()+INTERVAL '180 seconds',
    running BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (workspace_id,peer_id,request_id)
);
CREATE INDEX IF NOT EXISTS idx_peer_requests_expiry ON cc_peer_requests(expires_at);
-- Content-free heads survive evidence retention; a purged latest revision never exposes a superseded trust root.
CREATE TABLE IF NOT EXISTS cc_assurance_heads (
    workspace_id VARCHAR(64) NOT NULL,
    kind VARCHAR(32) NOT NULL,
    object_id UUID NOT NULL,
    epoch BIGINT NOT NULL CHECK (epoch>0),
    revision VARCHAR(64) NOT NULL CHECK (revision ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (workspace_id,kind,object_id,epoch)
);
INSERT INTO cc_assurance_heads(workspace_id,kind,object_id,epoch,revision)
SELECT DISTINCT ON (workspace_id,kind,object_id) workspace_id,kind,object_id,epoch,revision
FROM cc_assurance_records ORDER BY workspace_id,kind,object_id,epoch DESC
ON CONFLICT (workspace_id,kind,object_id,epoch) DO NOTHING;
-- workflow:end

-- rule-history:begin
-- Install-wide rule configuration, like cc_rules. Exact content is envelope-encrypted.
CREATE TABLE IF NOT EXISTS cc_rule_versions (
    digest VARCHAR(64) PRIMARY KEY CHECK (digest ~ '^[0-9a-f]{64}$'),
    rule_id TEXT NOT NULL,
    rule_version INTEGER NOT NULL CHECK (rule_version > 0),
    ciphertext TEXT NOT NULL CHECK (ciphertext LIKE 'ccenc2:%'),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_rule_versions_rule ON cc_rule_versions(rule_id, recorded_at);
DROP TRIGGER IF EXISTS cc_rule_versions_immutable ON cc_rule_versions;
CREATE TRIGGER cc_rule_versions_immutable BEFORE DELETE ON cc_rule_versions
    FOR EACH ROW EXECUTE FUNCTION cc_workflow_immutable();
DROP TRIGGER IF EXISTS cc_rule_versions_rewrap ON cc_rule_versions;
CREATE TRIGGER cc_rule_versions_rewrap BEFORE UPDATE ON cc_rule_versions
    FOR EACH ROW EXECUTE FUNCTION cc_workflow_rewrap_only();
ALTER TABLE cc_rule_firings ADD COLUMN IF NOT EXISTS rule_digest VARCHAR(64) CHECK (rule_digest IS NULL OR rule_digest ~ '^[0-9a-f]{64}$');
ALTER TABLE cc_rule_firings ADD COLUMN IF NOT EXISTS correlation_id UUID;
ALTER TABLE cc_rule_firings ADD COLUMN IF NOT EXISTS tool_call_ref VARCHAR(64) CHECK (tool_call_ref IS NULL OR tool_call_ref ~ '^[0-9a-f]{64}$');
CREATE INDEX IF NOT EXISTS idx_rule_firings_correlation ON cc_rule_firings(correlation_id, created_at);
-- rule-history:end

-- Metadata-only M2b observations. Native validation excludes content and arbitrary labels.
CREATE TABLE IF NOT EXISTS cc_flight_events (
    workspace_id VARCHAR(64) NOT NULL,
    event_id UUID NOT NULL,
    request_id UUID NOT NULL,
    run_id UUID NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL CHECK (payload->>'kind' IN ('request','proposal','result')),
    PRIMARY KEY (workspace_id,event_id)
);
CREATE INDEX IF NOT EXISTS idx_flight_events_run ON cc_flight_events(workspace_id,run_id,observed_at,event_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_flight_events_tool ON cc_flight_events(workspace_id,request_id,(payload->>'kind'),(payload->>'tool_call_ref'))
    WHERE payload->>'kind' IN ('proposal','result') AND payload->>'tool_call_ref' IS NOT NULL;

-- Judges, rules and metric collections (design 2026-11-21). Additive and inert until the judges_rules flag is on.
-- Content-free: ids, hashes, counts, codes and money. Prompts are configuration (secret-scrubbed on save), never judged text.
CREATE TABLE IF NOT EXISTS cc_judges (
    judge_id       TEXT PRIMARY KEY,
    slug           TEXT NOT NULL CHECK (slug ~ '^[a-z0-9][a-z0-9_]{0,63}$'),
    name           TEXT NOT NULL CHECK (name <> ''),
    description    TEXT NOT NULL DEFAULT '',
    scope_kind     TEXT NOT NULL CHECK (scope_kind IN ('system','org','department','workspace','application','agent')),
    scope_id       TEXT NOT NULL DEFAULT '',
    org_id         TEXT NOT NULL DEFAULT '',
    workspace_id   TEXT,
    owner          TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','archived')),
    latest_version INTEGER NOT NULL DEFAULT 0,
    rev            INTEGER NOT NULL DEFAULT 1,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by     TEXT NOT NULL DEFAULT 'system',
    UNIQUE (scope_kind, scope_id, slug)
);
CREATE TABLE IF NOT EXISTS cc_judge_versions (
    judge_id     TEXT NOT NULL REFERENCES cc_judges(judge_id),
    version      INTEGER NOT NULL CHECK (version >= 1),
    state        TEXT NOT NULL DEFAULT 'draft' CHECK (state IN ('draft','published','retired')),
    body         JSONB NOT NULL,
    body_hash    TEXT NOT NULL DEFAULT '',
    notes        TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   TEXT NOT NULL DEFAULT 'system',
    published_at TIMESTAMPTZ,
    PRIMARY KEY (judge_id, version)
);
CREATE OR REPLACE FUNCTION cc_judge_version_immutable() RETURNS trigger AS $$
BEGIN
    IF OLD.state IN ('published','retired') AND (NEW.body IS DISTINCT FROM OLD.body OR NEW.body_hash IS DISTINCT FROM OLD.body_hash) THEN
        RAISE EXCEPTION 'a published judge version is immutable';
    END IF;
    IF OLD.state = 'published' AND NEW.state = 'draft' THEN
        RAISE EXCEPTION 'a published judge version cannot become a draft';
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS cc_judge_version_immutable_t ON cc_judge_versions;
CREATE TRIGGER cc_judge_version_immutable_t BEFORE UPDATE ON cc_judge_versions
    FOR EACH ROW EXECUTE FUNCTION cc_judge_version_immutable();
CREATE TABLE IF NOT EXISTS cc_judge_rules (
    rule_id        TEXT PRIMARY KEY,
    name           TEXT NOT NULL CHECK (name <> ''),
    scope_kind     TEXT NOT NULL CHECK (scope_kind IN ('org','department','workspace','application','agent')),
    scope_id       TEXT NOT NULL DEFAULT '',
    org_id         TEXT NOT NULL DEFAULT '',
    workspace_id   TEXT,
    enabled        BOOLEAN NOT NULL DEFAULT FALSE,
    trigger        TEXT NOT NULL DEFAULT 'run_completed' CHECK (trigger IN ('run_completed')),
    sample_pct     NUMERIC(5,2) NOT NULL CHECK (sample_pct >= 0 AND sample_pct <= 100),
    filters        JSONB NOT NULL DEFAULT '{}'::jsonb,
    target_kind    TEXT NOT NULL CHECK (target_kind IN ('judge','collection')),
    target_id      TEXT NOT NULL,
    target_version INTEGER NOT NULL CHECK (target_version >= 1),
    daily_cap_usd  NUMERIC(10,4) NOT NULL CHECK (daily_cap_usd > 0),
    priority       INTEGER NOT NULL DEFAULT 0,
    rev            INTEGER NOT NULL DEFAULT 1,
    state          JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by     TEXT NOT NULL DEFAULT 'system',
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by     TEXT NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS cc_judge_collections (
    collection_id  TEXT PRIMARY KEY,
    slug           TEXT NOT NULL CHECK (slug ~ '^[a-z0-9][a-z0-9_]{0,63}$'),
    name           TEXT NOT NULL CHECK (name <> ''),
    description    TEXT NOT NULL DEFAULT '',
    scope_kind     TEXT NOT NULL CHECK (scope_kind IN ('org','department','workspace','application','agent')),
    scope_id       TEXT NOT NULL DEFAULT '',
    org_id         TEXT NOT NULL DEFAULT '',
    workspace_id   TEXT,
    owner          TEXT NOT NULL DEFAULT '',
    latest_version INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','archived')),
    rev            INTEGER NOT NULL DEFAULT 1,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by     TEXT NOT NULL DEFAULT 'system',
    UNIQUE (scope_kind, scope_id, slug)
);
CREATE TABLE IF NOT EXISTS cc_judge_collection_versions (
    collection_id TEXT NOT NULL REFERENCES cc_judge_collections(collection_id),
    version       INTEGER NOT NULL CHECK (version >= 1),
    state         TEXT NOT NULL DEFAULT 'draft' CHECK (state IN ('draft','published','retired')),
    members       JSONB NOT NULL,
    body_hash     TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by    TEXT NOT NULL DEFAULT 'system',
    PRIMARY KEY (collection_id, version)
);
CREATE TABLE IF NOT EXISTS cc_judge_executions (
    execution_id       BIGSERIAL PRIMARY KEY,
    workspace_id       TEXT NOT NULL,
    run_id             TEXT,
    dataset_name       TEXT,
    dataset_item_id    TEXT,
    eval_run_id        TEXT,
    judge_id           TEXT NOT NULL,
    judge_version      INTEGER NOT NULL,
    rule_id            TEXT,
    collection_id      TEXT,
    collection_version INTEGER,
    trigger            TEXT NOT NULL CHECK (trigger IN ('rule','collection_apply','test','manual')),
    state              TEXT NOT NULL CHECK (state IN ('queued','claimed','done','failed','dead','unscored') OR state LIKE 'skipped\_%'),
    skip_code          TEXT NOT NULL DEFAULT '',
    error_code         TEXT NOT NULL DEFAULT '',
    attempts           INTEGER NOT NULL DEFAULT 0,
    model_returned     TEXT NOT NULL DEFAULT '',
    tokens_in          INTEGER NOT NULL DEFAULT 0,
    tokens_out         INTEGER NOT NULL DEFAULT 0,
    cost_usd           DOUBLE PRECISION NOT NULL DEFAULT 0,
    latency_ms         DOUBLE PRECISION NOT NULL DEFAULT 0,
    agent              TEXT NOT NULL DEFAULT '',
    application_id     TEXT NOT NULL DEFAULT '',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at         TIMESTAMPTZ,
    finished_at        TIMESTAMPTZ,
    next_attempt_at    TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_judge_exec_unique ON cc_judge_executions(workspace_id, run_id, judge_id, judge_version)
    WHERE run_id IS NOT NULL AND trigger = 'rule' AND state <> 'skipped_duplicate';
CREATE INDEX IF NOT EXISTS idx_judge_exec_ws_time ON cc_judge_executions(workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_judge_exec_rule ON cc_judge_executions(rule_id, created_at DESC);
CREATE TABLE IF NOT EXISTS cc_judge_spend_day (
    workspace_id TEXT NOT NULL,
    day          DATE NOT NULL,
    rule_id      TEXT NOT NULL DEFAULT '',
    judge_id     TEXT NOT NULL DEFAULT '',
    reserved_usd DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (reserved_usd >= 0),
    settled_usd  DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (settled_usd >= 0),
    PRIMARY KEY (workspace_id, day, rule_id, judge_id)
);
-- Audited record that a cap stopped calls (one row per rule per day per cause): the proof the hard stop fired.
CREATE TABLE IF NOT EXISTS cc_judge_cap_events (
    event_id     BIGSERIAL PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    rule_id      TEXT NOT NULL DEFAULT '',
    day          DATE NOT NULL,
    code         TEXT NOT NULL CHECK (code IN ('rule_cap','workspace_cap','kill_switch','breaker')),
    spent_usd    DOUBLE PRECISION NOT NULL DEFAULT 0,
    cap_usd      DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, rule_id, day, code)
);
-- Model connections and roles (master plan 4A, track E16). Additive. Content-free: a connection holds a credential
-- REFERENCE (env:NAME or file:PATH), never a value; a binding holds ids, a model name, a cap and a handling level.
-- Definitions sit on the scope ladder like judges; per-workspace use counters are direct rows.
CREATE TABLE IF NOT EXISTS cc_model_connections (
    connection_id  TEXT PRIMARY KEY,
    name           TEXT NOT NULL CHECK (name <> ''),
    provider       TEXT NOT NULL CHECK (provider IN ('anthropic','openai','azure_openai','bedrock','vertex','mistral','openrouter','ollama','lm_studio','vllm','litellm','openai_compatible')),
    endpoint       TEXT NOT NULL DEFAULT '',
    credential_ref TEXT NOT NULL DEFAULT '' CHECK (credential_ref = '' OR credential_ref LIKE 'env:%' OR credential_ref LIKE 'file:%'),
    data_class     TEXT NOT NULL CHECK (data_class IN ('local','self_hosted','third_party')),
    content_allowed TEXT NOT NULL DEFAULT 'none' CHECK (content_allowed IN ('none','redacted','full')),
    models         JSONB NOT NULL DEFAULT '[]'::jsonb,
    cost_table     JSONB NOT NULL DEFAULT '{}'::jsonb,
    settings       JSONB NOT NULL DEFAULT '{}'::jsonb,
    enabled        BOOLEAN NOT NULL DEFAULT TRUE,
    last_test      JSONB,
    scope_kind     TEXT NOT NULL CHECK (scope_kind IN ('system','org','department','workspace','application','agent')),
    scope_id       TEXT NOT NULL DEFAULT '',
    org_id         TEXT NOT NULL DEFAULT '',
    workspace_id   TEXT,
    rev            INTEGER NOT NULL DEFAULT 1,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by     TEXT NOT NULL DEFAULT 'system',
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by     TEXT NOT NULL DEFAULT 'system',
    UNIQUE (scope_kind, scope_id, name)
);
CREATE TABLE IF NOT EXISTS cc_model_bindings (
    binding_id     TEXT PRIMARY KEY,
    role           TEXT NOT NULL CHECK (role IN ('upstream','judge','compressor','classifier','router','embedder')),
    connection_id  TEXT NOT NULL REFERENCES cc_model_connections(connection_id),
    model          TEXT NOT NULL DEFAULT '',
    fallback       JSONB,
    handling       TEXT NOT NULL DEFAULT 'metadata_only' CHECK (handling IN ('metadata_only','redacted','full')),
    spend_cap_usd_day DOUBLE PRECISION CHECK (spend_cap_usd_day IS NULL OR spend_cap_usd_day >= 0),
    timeout_s      DOUBLE PRECISION,
    enabled        BOOLEAN NOT NULL DEFAULT TRUE,
    scope_kind     TEXT NOT NULL CHECK (scope_kind IN ('system','org','department','workspace','application','agent')),
    scope_id       TEXT NOT NULL DEFAULT '',
    org_id         TEXT NOT NULL DEFAULT '',
    workspace_id   TEXT,
    rev            INTEGER NOT NULL DEFAULT 1,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by     TEXT NOT NULL DEFAULT 'system',
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by     TEXT NOT NULL DEFAULT 'system',
    UNIQUE (scope_kind, scope_id, role)
);
-- Per workspace, per day, per role: money spent and how often the fallback or the deterministic path was used.
CREATE TABLE IF NOT EXISTS cc_model_use_day (
    workspace_id  TEXT NOT NULL,
    day           DATE NOT NULL,
    role          TEXT NOT NULL,
    connection_id TEXT NOT NULL DEFAULT '',
    calls         INTEGER NOT NULL DEFAULT 0 CHECK (calls >= 0),
    spent_usd     DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (spent_usd >= 0),
    fallbacks     INTEGER NOT NULL DEFAULT 0 CHECK (fallbacks >= 0),
    fail_open     INTEGER NOT NULL DEFAULT 0 CHECK (fail_open >= 0),
    PRIMARY KEY (workspace_id, day, role, connection_id)

);
-- Configurable, governed judges (design 2026-11-22). Additive: a version gains a review stage, a judge its pinned active
-- version; the organization/workspace policy, saved test sets and the action and breach logs are new. Content-free except the
-- saved test set, which holds scrubbed examples an admin pasted on purpose (refused unless content storage is on).
ALTER TABLE cc_judge_versions ADD COLUMN IF NOT EXISTS stage TEXT NOT NULL DEFAULT 'draft';
ALTER TABLE cc_judge_versions ADD COLUMN IF NOT EXISTS edited_by TEXT NOT NULL DEFAULT '';
ALTER TABLE cc_judge_versions ADD COLUMN IF NOT EXISTS submitted_by TEXT NOT NULL DEFAULT '';
ALTER TABLE cc_judge_versions ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMPTZ;
ALTER TABLE cc_judge_versions ADD COLUMN IF NOT EXISTS approved_by TEXT NOT NULL DEFAULT '';
ALTER TABLE cc_judge_versions ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ;
ALTER TABLE cc_judge_versions ADD COLUMN IF NOT EXISTS retired_at TIMESTAMPTZ;
ALTER TABLE cc_judge_versions DROP CONSTRAINT IF EXISTS cc_judge_versions_stage_check;
ALTER TABLE cc_judge_versions ADD CONSTRAINT cc_judge_versions_stage_check CHECK (stage IN ('draft','in_review','approved','active','retired'));
-- versions published before stages existed are usable: they count as approved (nobody is asked to re-approve them)
UPDATE cc_judge_versions SET stage = 'approved', approved_by = CASE WHEN approved_by = '' THEN created_by ELSE approved_by END
    WHERE state = 'published' AND stage = 'draft';
ALTER TABLE cc_judges ADD COLUMN IF NOT EXISTS active_version INTEGER;
ALTER TABLE cc_judge_cap_events DROP CONSTRAINT IF EXISTS cc_judge_cap_events_code_check;
ALTER TABLE cc_judge_cap_events ADD CONSTRAINT cc_judge_cap_events_code_check
    CHECK (code IN ('rule_cap','workspace_cap','kill_switch','breaker','judge_cap','org_cap','rate_limit'));
CREATE TABLE IF NOT EXISTS cc_judge_policy (
    policy_id    TEXT PRIMARY KEY,
    scope_kind   TEXT NOT NULL CHECK (scope_kind IN ('org','workspace')),
    scope_id     TEXT NOT NULL,
    org_id       TEXT NOT NULL DEFAULT '',
    workspace_id TEXT,
    policy       JSONB NOT NULL DEFAULT '{}'::jsonb,
    rev          INTEGER NOT NULL DEFAULT 1,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   TEXT NOT NULL DEFAULT 'system',
    UNIQUE (scope_kind, scope_id)
);
CREATE TABLE IF NOT EXISTS cc_judge_test_sets (
    set_id       TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    judge_id     TEXT NOT NULL DEFAULT '',
    name         TEXT NOT NULL CHECK (name <> ''),
    items        JSONB NOT NULL DEFAULT '[]'::jsonb,
    rev          INTEGER NOT NULL DEFAULT 1,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   TEXT NOT NULL DEFAULT 'system'
);
CREATE INDEX IF NOT EXISTS idx_judge_test_sets_ws ON cc_judge_test_sets(workspace_id, judge_id);
CREATE TABLE IF NOT EXISTS cc_judge_action_log (
    action_id    BIGSERIAL PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    execution_id BIGINT,
    judge_id     TEXT NOT NULL DEFAULT '',
    judge_version INTEGER NOT NULL DEFAULT 0,
    run_id       TEXT,
    verdict      TEXT NOT NULL DEFAULT '',
    action       TEXT NOT NULL DEFAULT '',
    tag          TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_judge_action_ws ON cc_judge_action_log(workspace_id, judge_id, created_at DESC);
CREATE TABLE IF NOT EXISTS cc_judge_breaches (
    breach_id    BIGSERIAL PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    judge_id     TEXT NOT NULL DEFAULT '',
    judge_version INTEGER NOT NULL DEFAULT 0,
    day          DATE NOT NULL,
    pass_rate    DOUBLE PRECISION NOT NULL DEFAULT 0,
    samples      INTEGER NOT NULL DEFAULT 0,
    min_pass_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, judge_id, judge_version, day)
);
-- Enforcement coverage (governance plan G-D): a daily roll-up of classified call-node counts per workspace and application
-- (recomputable from cc_exec_events, rewritten idempotently) and the coverage targets with their alert state. Counts and
-- bounded node labels only, never content. Scope-ladder rows (RLS shape `scope_ladder`): a daily row is workspace scoped.
CREATE TABLE IF NOT EXISTS cc_coverage_daily (
    org_id             TEXT NOT NULL,
    workspace_id       TEXT NOT NULL,
    scope_kind         TEXT NOT NULL DEFAULT 'workspace' CHECK (scope_kind = 'workspace'),
    scope_id           TEXT NOT NULL,
    application_id     TEXT NOT NULL DEFAULT '',
    day                DATE NOT NULL,
    governed           BIGINT NOT NULL DEFAULT 0 CHECK (governed >= 0),
    bypass             BIGINT NOT NULL DEFAULT 0 CHECK (bypass >= 0),
    degraded           BIGINT NOT NULL DEFAULT 0 CHECK (degraded >= 0),
    unsigned           BIGINT NOT NULL DEFAULT 0 CHECK (unsigned >= 0),
    unknown            BIGINT NOT NULL DEFAULT 0 CHECK (unknown >= 0),
    attested           BIGINT NOT NULL DEFAULT 0 CHECK (attested >= 0),
    tripwire_armed     BOOLEAN NOT NULL DEFAULT FALSE,
    detail             JSONB NOT NULL DEFAULT '{}' CHECK (octet_length(detail::text) <= 16384),
    classifier_version INTEGER NOT NULL DEFAULT 1,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, application_id, day)
);
CREATE INDEX IF NOT EXISTS idx_coverage_daily_day ON cc_coverage_daily(workspace_id, day DESC);
-- Capability coverage trend (capability_coverage.snapshot): one row per workspace, UTC day and angle with the counts Rust's
-- capability_matrix returned; pct is Rust's percentage (NULL when covered + gap is 0). Counts only. RLS shape `direct`.
CREATE TABLE IF NOT EXISTS cc_capability_coverage_daily (
    workspace_id  TEXT NOT NULL,
    day           DATE NOT NULL,
    angle         TEXT NOT NULL,
    covered       BIGINT NOT NULL DEFAULT 0 CHECK (covered >= 0),
    gap           BIGINT NOT NULL DEFAULT 0 CHECK (gap >= 0),
    not_supported BIGINT NOT NULL DEFAULT 0 CHECK (not_supported >= 0),
    pct           DOUBLE PRECISION,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, day, angle)
);
CREATE TABLE IF NOT EXISTS cc_coverage_targets (
    id           TEXT PRIMARY KEY,
    org_id       TEXT NOT NULL,
    scope_kind   TEXT NOT NULL CHECK (scope_kind IN ('org','workspace','application')),
    scope_id     TEXT NOT NULL,
    workspace_id TEXT,
    target_pct   DOUBLE PRECISION NOT NULL CHECK (target_pct > 0 AND target_pct <= 100),
    min_calls    INTEGER NOT NULL DEFAULT 10 CHECK (min_calls >= 1),
    window_days  INTEGER NOT NULL DEFAULT 3 CHECK (window_days BETWEEN 1 AND 30),
    margin_pct   DOUBLE PRECISION NOT NULL DEFAULT 2 CHECK (margin_pct >= 0 AND margin_pct <= 50),
    alerts_on    BOOLEAN NOT NULL DEFAULT FALSE,
    alert_state  JSONB NOT NULL DEFAULT '{}',
    updated_by   TEXT NOT NULL DEFAULT '',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (org_id, scope_kind, scope_id)
);
-- Extensions (tracks E10/E13/E14). Additive. A row is the install of one extension at a scope (the manifest as validated,
-- its computed risk, its integrity label); cc_extension_state holds where it is ENABLED (scope ladder: it only narrows) and the
-- approval requests of risky ones. Content-free: the manifest names a secret REFERENCE, never a value. Scope-ladder RLS shape.
CREATE TABLE IF NOT EXISTS cc_extensions (
    extension_id  TEXT NOT NULL CHECK (extension_id ~ '^[a-z0-9-]{2,40}[.][a-z0-9-]{2,40}$'),
    version       TEXT NOT NULL CHECK (version <> ''),
    name          TEXT NOT NULL CHECK (name <> ''),
    kind          TEXT NOT NULL CHECK (kind IN ('pack','connector','judge','enrichment')),
    publisher     TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'installed' CHECK (status IN ('installed','reviewed','enabled','disabled','killed','removed')),
    risky         BOOLEAN NOT NULL DEFAULT FALSE,
    signature     TEXT NOT NULL DEFAULT 'unsigned' CHECK (signature IN ('unsigned','trusted','untrusted_key')),
    content_hash  TEXT NOT NULL DEFAULT '',
    permissions   JSONB NOT NULL DEFAULT '[]'::jsonb,
    manifest      JSONB NOT NULL DEFAULT '{}'::jsonb,
    reviewed_by   TEXT NOT NULL DEFAULT '',
    reviewed_at   TIMESTAMPTZ,
    scope_kind    TEXT NOT NULL CHECK (scope_kind IN ('system','org','workspace')),
    scope_id      TEXT NOT NULL DEFAULT '',
    org_id        TEXT NOT NULL DEFAULT '',
    workspace_id  TEXT,
    installed_by  TEXT NOT NULL DEFAULT 'system',
    installed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (scope_kind, scope_id, extension_id)
);
CREATE TABLE IF NOT EXISTS cc_extension_state (
    state_id      TEXT PRIMARY KEY,
    extension_id  TEXT NOT NULL CHECK (extension_id ~ '^[a-z0-9-]{2,40}[.][a-z0-9-]{2,40}$'),
    scope_kind    TEXT NOT NULL CHECK (scope_kind IN ('system','org','workspace')),
    scope_id      TEXT NOT NULL DEFAULT '',
    org_id        TEXT NOT NULL DEFAULT '',
    workspace_id  TEXT,
    state         TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','enabled','disabled','rejected','cancelled')),
    risky         BOOLEAN NOT NULL DEFAULT FALSE,
    approval_code TEXT NOT NULL DEFAULT '',
    requested_by  TEXT NOT NULL DEFAULT 'system',
    requested_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_by    TEXT NOT NULL DEFAULT '',
    decided_at    TIMESTAMPTZ,
    decision_note TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_extension_state_live ON cc_extension_state(extension_id, scope_kind, scope_id) WHERE state IN ('enabled','pending');
CREATE INDEX IF NOT EXISTS idx_extension_state_time ON cc_extension_state(requested_at DESC);
ALTER TABLE cc_eval_scores ADD COLUMN IF NOT EXISTS judge_id TEXT;
ALTER TABLE cc_eval_scores ADD COLUMN IF NOT EXISTS judge_version INTEGER;
ALTER TABLE cc_eval_scores ADD COLUMN IF NOT EXISTS rule_id TEXT;
ALTER TABLE cc_eval_scores ADD COLUMN IF NOT EXISTS collection_id TEXT;
ALTER TABLE cc_eval_scores ADD COLUMN IF NOT EXISTS execution_id BIGINT;
CREATE INDEX IF NOT EXISTS idx_eval_scores_judge ON cc_eval_scores(workspace_id, judge_id, judge_version, created_at DESC) WHERE judge_id IS NOT NULL;

-- Connector instances (track E4, plan 2026-11-22). Additive and inert until a connector is configured. The config holds
-- secret REFERENCES (env:NAME, file:/path), never secret values; Rust validates it. Dead letters are metadata only.
-- All three tables sit on the scope ladder (org_id, workspace_id nullable). Not to be confused with cc_connectors
-- (the Databricks data connectors).
CREATE TABLE IF NOT EXISTS cc_integration_connectors (
    connector_id TEXT PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind ~ '^[a-z][a-z0-9_]{0,63}$'),
    name         TEXT NOT NULL CHECK (name <> ''),
    scope_kind   TEXT NOT NULL CHECK (scope_kind IN ('org','workspace')),
    scope_id     TEXT NOT NULL DEFAULT '',
    org_id       TEXT NOT NULL DEFAULT '',
    workspace_id TEXT,
    config       JSONB NOT NULL DEFAULT '{}'::jsonb,
    failure_mode TEXT NOT NULL DEFAULT 'fail_open' CHECK (failure_mode IN ('fail_open','fail_closed')),
    enabled      BOOLEAN NOT NULL DEFAULT FALSE,
    rev          INTEGER NOT NULL DEFAULT 1,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   TEXT NOT NULL DEFAULT 'system',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   TEXT NOT NULL DEFAULT 'system',
    UNIQUE (scope_kind, scope_id, name)
);
CREATE TABLE IF NOT EXISTS cc_integration_state (
    connector_id     TEXT PRIMARY KEY,
    scope_kind       TEXT NOT NULL CHECK (scope_kind IN ('org','workspace')),
    scope_id         TEXT NOT NULL DEFAULT '',
    org_id           TEXT NOT NULL DEFAULT '',
    workspace_id     TEXT,
    cursor           TEXT NOT NULL DEFAULT '',
    queued           BIGINT NOT NULL DEFAULT 0,
    dropped          BIGINT NOT NULL DEFAULT 0,
    dead_lettered    BIGINT NOT NULL DEFAULT 0,
    delivered        BIGINT NOT NULL DEFAULT 0,
    last_ok_at       TIMESTAMPTZ,
    last_error_at    TIMESTAMPTZ,
    last_error_class TEXT NOT NULL DEFAULT '',
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_integration_dead_letters (
    dead_letter_id BIGSERIAL PRIMARY KEY,
    connector_id   TEXT NOT NULL,
    scope_kind     TEXT NOT NULL CHECK (scope_kind IN ('org','workspace')),
    scope_id       TEXT NOT NULL DEFAULT '',
    org_id         TEXT NOT NULL DEFAULT '',
    workspace_id   TEXT,
    event_id       TEXT NOT NULL,
    event_class    TEXT NOT NULL,
    error_class    TEXT NOT NULL,
    reason         TEXT NOT NULL,
    attempts       INTEGER NOT NULL DEFAULT 1,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_integration_dead_letters ON cc_integration_dead_letters(connector_id, created_at DESC);
-- Admin feature switches (plan 2026-11-22 ecosystem-and-feature-control, track E3). One table, two kinds of row:
--   state 'active' / 'lifted': a NARROWING (a feature switched off at one level: system = the install, org, workspace);
--   state 'pending' / 'applied' / 'rejected' / 'cancelled': a REQUEST, with the plan the Rust core made, who asked and who
--   approved. A lower level can only narrow what a higher one allows (decided in Rust, cc-policy::feature_control).
-- The scope-ladder RLS shape (scope_kind, scope_id, org_id, workspace_id): system rows are every tenant's to read.
CREATE TABLE IF NOT EXISTS cc_feature_state (
    request_id      TEXT PRIMARY KEY,
    feature_id      TEXT NOT NULL CHECK (feature_id ~ '^[a-z0-9_:.-]{1,80}$'),
    scope_kind      TEXT NOT NULL CHECK (scope_kind IN ('system','org','department','workspace')),
    scope_id        TEXT NOT NULL DEFAULT '',
    org_id          TEXT NOT NULL DEFAULT '',
    workspace_id    TEXT,
    desired        TEXT NOT NULL CHECK (desired IN ('on','off')),
    state           TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','active','lifted','applied','rejected','cancelled')),
    kill            BOOLEAN NOT NULL DEFAULT FALSE,
    risky           BOOLEAN NOT NULL DEFAULT FALSE,
    plan            JSONB NOT NULL DEFAULT '{}'::jsonb,
    source_request  TEXT NOT NULL DEFAULT '',
    approval_code   TEXT NOT NULL DEFAULT '',
    requested_by    TEXT NOT NULL DEFAULT 'system',
    requested_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_by      TEXT NOT NULL DEFAULT '',
    decided_at      TIMESTAMPTZ,
    decision_note   TEXT NOT NULL DEFAULT ''
);
-- the department rung (organization tree, 2026-11-23): a database from before it widens the check once
ALTER TABLE cc_feature_state DROP CONSTRAINT IF EXISTS cc_feature_state_scope_kind_check;
ALTER TABLE cc_feature_state ADD CONSTRAINT cc_feature_state_scope_kind_check CHECK (scope_kind IN ('system','org','department','workspace'));
CREATE UNIQUE INDEX IF NOT EXISTS uq_feature_state_active ON cc_feature_state(feature_id, scope_kind, scope_id) WHERE state = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS uq_feature_state_pending ON cc_feature_state(feature_id, scope_kind, scope_id) WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS idx_feature_state_time ON cc_feature_state(requested_at DESC);
-- Compliance frameworks (2026-11-23). Which frameworks an admin enabled per scope, each scan's result, and manual attestations.
-- Metadata only: statuses, counts and evidence FACTS (a mode, a count, a flag); never content, keys or secrets. All three tables
-- sit on the scope ladder (scope_kind system/org/department/workspace; org_id and workspace_id as on cc_extension_state).
CREATE TABLE IF NOT EXISTS cc_compliance_frameworks (
    framework_id TEXT NOT NULL CHECK (framework_id ~ '^[a-z0-9_]{2,30}$'),
    scope_kind   TEXT NOT NULL CHECK (scope_kind IN ('system','org','department','workspace')),
    scope_id     TEXT NOT NULL DEFAULT '',
    org_id       TEXT NOT NULL DEFAULT '',
    workspace_id TEXT,
    enabled      BOOLEAN NOT NULL DEFAULT TRUE,
    changed_by   TEXT NOT NULL DEFAULT 'system',
    changed_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (framework_id, scope_kind, scope_id)
);
CREATE TABLE IF NOT EXISTS cc_compliance_scans (
    scan_id       TEXT PRIMARY KEY,
    framework_id  TEXT NOT NULL CHECK (framework_id ~ '^[a-z0-9_]{2,30}$'),
    scope_kind    TEXT NOT NULL CHECK (scope_kind IN ('system','org','department','workspace')),
    scope_id      TEXT NOT NULL DEFAULT '',
    org_id        TEXT NOT NULL DEFAULT '',
    workspace_id  TEXT,
    readiness_pct INTEGER NOT NULL DEFAULT 0,
    counts        JSONB NOT NULL DEFAULT '{}'::jsonb,
    result        JSONB NOT NULL DEFAULT '{}'::jsonb,
    trigger       TEXT NOT NULL DEFAULT 'manual' CHECK (trigger IN ('manual','scheduled')),
    scanned_by    TEXT NOT NULL DEFAULT 'system',
    scanned_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_compliance_scans_scope ON cc_compliance_scans(framework_id, scope_kind, scope_id, scanned_at DESC);
CREATE TABLE IF NOT EXISTS cc_compliance_attestations (
    attestation_id TEXT PRIMARY KEY,
    framework_id   TEXT NOT NULL CHECK (framework_id ~ '^[a-z0-9_]{2,30}$'),
    control_id     TEXT NOT NULL CHECK (control_id ~ '^[a-z0-9_.-]{3,80}$'),
    scope_kind     TEXT NOT NULL CHECK (scope_kind IN ('system','org','department','workspace')),
    scope_id       TEXT NOT NULL DEFAULT '',
    org_id         TEXT NOT NULL DEFAULT '',
    workspace_id   TEXT,
    outcome        TEXT NOT NULL DEFAULT 'attested' CHECK (outcome IN ('attested','not_applicable')),
    note           TEXT NOT NULL DEFAULT '',
    attested_by    TEXT NOT NULL,
    attested_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_compliance_attest_scope ON cc_compliance_attestations(framework_id, scope_kind, scope_id, control_id, attested_at DESC);
-- Trust data (plan 2026-11-22). Metadata only: counts, days, model names and dollars; never file text or prompts.
-- An imported provider usage export (invoice reconciliation): one row per import, one row per day and model.
CREATE TABLE IF NOT EXISTS cc_invoice_imports (
    import_id    TEXT PRIMARY KEY,
    org_id       TEXT NOT NULL,
    provider     TEXT NOT NULL,
    file_name    TEXT NOT NULL DEFAULT '',
    file_sha256  TEXT NOT NULL DEFAULT '',
    period_start DATE,
    period_end   DATE,
    row_count    INTEGER NOT NULL DEFAULT 0,
    rows_skipped INTEGER NOT NULL DEFAULT 0,
    has_tokens   BOOLEAN NOT NULL DEFAULT TRUE,
    has_cost     BOOLEAN NOT NULL DEFAULT FALSE,
    imported_by  TEXT NOT NULL DEFAULT '',
    imported_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_invoice_imports_org ON cc_invoice_imports(org_id, imported_at DESC);
CREATE TABLE IF NOT EXISTS cc_invoice_lines (
    import_id          TEXT NOT NULL,
    org_id             TEXT NOT NULL,
    day                DATE NOT NULL,
    model              TEXT NOT NULL,
    input_tokens       BIGINT NOT NULL DEFAULT 0,
    output_tokens      BIGINT NOT NULL DEFAULT 0,
    cache_read_tokens  BIGINT NOT NULL DEFAULT 0,
    cache_write_tokens BIGINT NOT NULL DEFAULT 0,
    cost_usd           DOUBLE PRECISION,
    has_tokens         BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (import_id, day, model)
);
-- Usage pull (a connector of kind usage_pull_*): one STANDING import per connector, keyed (import_id, day, model), so a
-- daily pull replaces its days instead of adding rows. `source` tells Reconciliation how a comparison got there.
ALTER TABLE cc_invoice_imports ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'imported';
ALTER TABLE cc_invoice_imports ADD COLUMN IF NOT EXISTS connector_id TEXT NOT NULL DEFAULT '';
ALTER TABLE cc_invoice_imports ADD COLUMN IF NOT EXISTS last_pulled_at TIMESTAMPTZ;
-- One row per pull run (metadata only: window, counts, outcome class; never a response body, a URL or a key).
CREATE TABLE IF NOT EXISTS cc_usage_pull_runs (
    run_id       BIGSERIAL PRIMARY KEY,
    connector_id TEXT NOT NULL,
    org_id       TEXT NOT NULL,
    provider     TEXT NOT NULL,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at  TIMESTAMPTZ,
    outcome      TEXT NOT NULL DEFAULT 'running' CHECK (outcome IN ('running','ok','failed','nothing')),
    trigger_kind TEXT NOT NULL DEFAULT 'schedule',
    window_start DATE,
    window_end   DATE,
    pages        INTEGER NOT NULL DEFAULT 0,
    requests     INTEGER NOT NULL DEFAULT 0,
    day_rows     INTEGER NOT NULL DEFAULT 0,
    error_class  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_usage_pull_runs ON cc_usage_pull_runs(connector_id, started_at DESC);
-- What the control plane saw of each embedded usage batch: the signature verdict, the client's sequence number, the
-- row count. A signed, accepted sequence number is unique per host, so a replay can never be accepted twice.
CREATE TABLE IF NOT EXISTS cc_ingest_batches (
    batch_id     BIGSERIAL PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    host_id      TEXT NOT NULL,
    batch_seq    BIGINT NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'unsigned',
    signature_ok BOOLEAN,
    accepted     BOOLEAN NOT NULL DEFAULT TRUE,
    row_count    INTEGER NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ingest_batches_seq ON cc_ingest_batches(workspace_id, host_id, batch_seq) WHERE accepted AND batch_seq > 0;
CREATE INDEX IF NOT EXISTS idx_ingest_batches_ws_time ON cc_ingest_batches(workspace_id, created_at DESC);
-- Sampled shadow runs (off by default): measured versus estimated saving, the day's spend and the audited cap events.
CREATE TABLE IF NOT EXISTS cc_shadow_runs (
    shadow_id             BIGSERIAL PRIMARY KEY,
    workspace_id          TEXT NOT NULL,
    request_id            TEXT NOT NULL,
    run_id                UUID,
    model                 TEXT NOT NULL DEFAULT '',
    actual_input_tokens   BIGINT NOT NULL DEFAULT 0,
    shadow_input_tokens   BIGINT NOT NULL DEFAULT 0,
    estimated_saved_tokens BIGINT NOT NULL DEFAULT 0,
    measured_saved_tokens BIGINT NOT NULL DEFAULT 0,
    verdict               TEXT NOT NULL DEFAULT '',
    cost_usd              DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, request_id)
);
CREATE TABLE IF NOT EXISTS cc_shadow_spend_day (
    workspace_id TEXT NOT NULL,
    day          DATE NOT NULL,
    reserved_usd DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (reserved_usd >= 0),
    settled_usd  DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (settled_usd >= 0),
    PRIMARY KEY (workspace_id, day)
);
CREATE TABLE IF NOT EXISTS cc_shadow_cap_events (
    event_id     BIGSERIAL PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    day          DATE NOT NULL,
    code         TEXT NOT NULL,
    spent_usd    DOUBLE PRECISION NOT NULL DEFAULT 0,
    cap_usd      DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, day, code)
);

-- Admin scope ladders (2026-11-24, docs/superpowers/specs/2026-11-24-admin-scope-ladders.md). Additive and guarded: a
-- normal start takes no table lock once these exist.
-- Alert channels get a scope (org by default, so every stored channel keeps working), a 'fallback only' flag for org
-- channels and a route (the logical name a rule's notify action asks for; empty = the channel's own id).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_rule_channels' AND column_name = 'scope_kind') THEN
        ALTER TABLE cc_rule_channels ADD COLUMN IF NOT EXISTS scope_kind TEXT NOT NULL DEFAULT 'org',
                                     ADD COLUMN IF NOT EXISTS scope_id TEXT NOT NULL DEFAULT '',
                                     ADD COLUMN IF NOT EXISTS fallback_only BOOLEAN NOT NULL DEFAULT FALSE,
                                     ADD COLUMN IF NOT EXISTS route TEXT NOT NULL DEFAULT '';
        ALTER TABLE cc_rule_channels ADD CONSTRAINT cc_rule_channels_scope_kind_check CHECK (scope_kind IN ('org','department','workspace'));
    END IF;
    -- the department rung of extensions and integrations: widen the scope_kind checks once
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_extensions'::regclass AND contype = 'c'
                   AND pg_get_constraintdef(oid) LIKE '%scope_kind%' AND pg_get_constraintdef(oid) LIKE '%department%') THEN
        ALTER TABLE cc_extensions DROP CONSTRAINT IF EXISTS cc_extensions_scope_kind_check;
        ALTER TABLE cc_extensions ADD CONSTRAINT cc_extensions_scope_kind_check CHECK (scope_kind IN ('system','org','department','workspace'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_extension_state'::regclass AND contype = 'c'
                   AND pg_get_constraintdef(oid) LIKE '%scope_kind%' AND pg_get_constraintdef(oid) LIKE '%department%') THEN
        ALTER TABLE cc_extension_state DROP CONSTRAINT IF EXISTS cc_extension_state_scope_kind_check;
        ALTER TABLE cc_extension_state ADD CONSTRAINT cc_extension_state_scope_kind_check CHECK (scope_kind IN ('system','org','department','workspace'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_integration_connectors'::regclass AND contype = 'c'
                   AND pg_get_constraintdef(oid) LIKE '%scope_kind%' AND pg_get_constraintdef(oid) LIKE '%department%') THEN
        ALTER TABLE cc_integration_connectors DROP CONSTRAINT IF EXISTS cc_integration_connectors_scope_kind_check;
        ALTER TABLE cc_integration_connectors ADD CONSTRAINT cc_integration_connectors_scope_kind_check CHECK (scope_kind IN ('org','department','workspace'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_integration_state'::regclass AND contype = 'c'
                   AND pg_get_constraintdef(oid) LIKE '%scope_kind%' AND pg_get_constraintdef(oid) LIKE '%department%') THEN
        ALTER TABLE cc_integration_state DROP CONSTRAINT IF EXISTS cc_integration_state_scope_kind_check;
        ALTER TABLE cc_integration_state ADD CONSTRAINT cc_integration_state_scope_kind_check CHECK (scope_kind IN ('org','department','workspace'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_integration_dead_letters'::regclass AND contype = 'c'
                   AND pg_get_constraintdef(oid) LIKE '%scope_kind%' AND pg_get_constraintdef(oid) LIKE '%department%') THEN
        ALTER TABLE cc_integration_dead_letters DROP CONSTRAINT IF EXISTS cc_integration_dead_letters_scope_kind_check;
        ALTER TABLE cc_integration_dead_letters ADD CONSTRAINT cc_integration_dead_letters_scope_kind_check CHECK (scope_kind IN ('org','department','workspace'));
    END IF;
END $$;
