-- Context Compiler telemetry schema — applied idempotently on first connection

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
CREATE INDEX IF NOT EXISTS idx_telemetry_span ON cc_telemetry(span_id) WHERE span_id IS NOT NULL;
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

-- Lineage: link runs to conversations and sessions (session -> conversation -> run -> tool)
ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS parent_span_id UUID;
ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS conversation_id VARCHAR(255) DEFAULT '';
ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS kind VARCHAR(20) DEFAULT 'run';
CREATE INDEX IF NOT EXISTS idx_spans_parent ON cc_spans(parent_span_id) WHERE parent_span_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_spans_conversation ON cc_spans(conversation_id) WHERE conversation_id <> '';
ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS name VARCHAR(255) DEFAULT '';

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
