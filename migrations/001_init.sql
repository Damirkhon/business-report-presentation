-- Original schema, before report types existed. A fresh database uses schema.sql instead;
-- applying 001 then 002 must produce the same structure.
CREATE TABLE report_runs (
    id          BIGSERIAL PRIMARY KEY,
    month       DATE        NOT NULL,
    status      TEXT        NOT NULL
                CHECK (status IN ('running', 'succeeded', 'failed', 'needs_review')),
    step        TEXT,
    deck_id     TEXT,
    error       TEXT,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);

-- At most one *running* report per month: the database enforces it.
CREATE UNIQUE INDEX one_running_run_per_month
    ON report_runs (month)
    WHERE status = 'running';
