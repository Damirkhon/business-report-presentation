ALTER TABLE report_runs ADD COLUMN report_type TEXT NOT NULL DEFAULT 'mbr';

DROP INDEX one_running_run_per_month;
CREATE UNIQUE INDEX one_running_run_per_type_month
    ON report_runs (report_type, month)
    WHERE status = 'running';