CREATE TABLE report_runs (
    id          BIGSERIAL PRIMARY KEY,
    report_type TEXT        NOT NULL,
    month       DATE        NOT NULL,
    status      TEXT        NOT NULL
                CHECK (status IN ('running', 'succeeded', 'failed', 'needs_review')),
    step        TEXT,
    deck_id     TEXT,
    error       TEXT,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    -- Who asked: {"transport": "slack", "channel": "C…", "thread_ts": "…"}; NULL elsewhere.
    origin      JSONB
);

-- At most one *running* run per report type and month: the database enforces it.
CREATE UNIQUE INDEX one_running_run_per_type_month
    ON report_runs (report_type, month)
    WHERE status = 'running';

-- Slack conversations (Phase 9): one row per thread, the trimmed history replaced after
-- every turn, deleted after a retention period.
CREATE TABLE agent_conversations (
    key        TEXT        PRIMARY KEY,  -- e.g. slack:C0123:1765432100.000100
    transport  TEXT        NOT NULL,
    messages   JSONB       NOT NULL,     -- Conversation.messages, OpenAI chat format
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX agent_conversations_updated_at ON agent_conversations (updated_at);
