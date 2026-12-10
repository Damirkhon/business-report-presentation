-- Phase 9: Slack conversations survive a restart, and runs remember who asked for them.

-- One row per conversation: the trimmed history, replaced after every turn.
CREATE TABLE agent_conversations (
    key        TEXT        PRIMARY KEY,  -- e.g. slack:C0123:1765432100.000100
    transport  TEXT        NOT NULL,
    messages   JSONB       NOT NULL,     -- Conversation.messages, OpenAI chat format
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Retention deletes by age.
CREATE INDEX agent_conversations_updated_at ON agent_conversations (updated_at);

-- Who asked: {"transport": "slack", "channel": "C…", "thread_ts": "…"}; NULL elsewhere.
ALTER TABLE report_runs ADD COLUMN origin JSONB;
