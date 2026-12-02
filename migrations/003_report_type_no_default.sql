-- The DEFAULT in 002 only existed to backfill rows from before report types.
-- New rows must always name their report type, as in schema.sql.
ALTER TABLE report_runs ALTER COLUMN report_type DROP DEFAULT;
