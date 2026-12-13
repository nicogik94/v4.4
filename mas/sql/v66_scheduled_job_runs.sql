-- v66 — Decision ledger, stage 3: the record of scheduled job runs
-- Run after sql/v65_decision_ledger_predictions.sql. Additive and re-runnable.
--
-- The API runs the daily decision-ledger job itself (mas/ledger_scheduler.py,
-- MAS_LEDGER_DAILY_JOB_ENABLED): it expires overdue predictions and refreshes
-- prior snapshots (jobs/update_priors.run_daily). One row per job records its
-- last run, so a second process, a restart or a --reload on the same day sees
-- that today's work is done, and a process starting after a day without a run
-- catches up. A Postgres advisory lock, not this table, keeps two processes
-- from running the job at once; the row is read and written inside that lock.
--
-- Ownership follows v64: core MAS uses one owner role for migrations and
-- runtime, so the table belongs to the owner of projects and carries no ACL.
-- The postflight below rejects any other owner or any grant.

BEGIN;

CREATE TABLE IF NOT EXISTS scheduled_job_runs (
    job_name VARCHAR(64) PRIMARY KEY,
    last_started_at TIMESTAMPTZ,
    last_finished_at TIMESTAMPTZ,
    last_succeeded_at TIMESTAMPTZ,
    -- The calendar day the last successful run covered (the job's "today").
    last_succeeded_on DATE,
    last_status VARCHAR(16) NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    last_result JSONB NOT NULL DEFAULT '{}'::jsonb,
    run_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    CONSTRAINT scheduled_job_runs_status_valid
        CHECK (last_status IN ('running', 'succeeded', 'failed')),
    CONSTRAINT scheduled_job_runs_success_dated
        CHECK ((last_succeeded_at IS NULL) = (last_succeeded_on IS NULL)),
    CONSTRAINT scheduled_job_runs_counts_valid
        CHECK (run_count >= 0 AND failure_count >= 0 AND failure_count <= run_count)
);

-- Postflight: CREATE TABLE IF NOT EXISTS does not repair an existing table, so
-- an earlier, different table of the same name must fail here, not later.
DO $$
DECLARE
    problem TEXT;
    projects_owner OID;
BEGIN
    WITH expected(col, typ, required) AS (VALUES
        ('job_name', 'character varying', true),
        ('last_started_at', 'timestamp with time zone', false),
        ('last_finished_at', 'timestamp with time zone', false),
        ('last_succeeded_at', 'timestamp with time zone', false),
        ('last_succeeded_on', 'date', false),
        ('last_status', 'character varying', true),
        ('last_error', 'text', true),
        ('last_result', 'jsonb', true),
        ('run_count', 'integer', true),
        ('failure_count', 'integer', true)
    ), actual AS (
        SELECT column_name::text AS col, data_type::text AS typ, is_nullable = 'NO' AS required
        FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'scheduled_job_runs'
    )
    SELECT string_agg(col || ' ' || typ, ', ') INTO problem FROM (
        (SELECT * FROM expected EXCEPT SELECT * FROM actual)
        UNION ALL
        (SELECT * FROM actual EXCEPT SELECT * FROM expected)
    ) drift;
    IF problem IS NOT NULL THEN
        RAISE EXCEPTION 'v66 postflight column drift on scheduled_job_runs: %', problem
            USING ERRCODE = 'invalid_schema_definition';
    END IF;

    SELECT string_agg(name, ', ') INTO problem
    FROM (VALUES
        ('scheduled_job_runs_pkey'),
        ('scheduled_job_runs_status_valid'),
        ('scheduled_job_runs_success_dated'),
        ('scheduled_job_runs_counts_valid')
    ) expected(name)
    WHERE NOT EXISTS (
        SELECT 1 FROM pg_constraint c
        JOIN pg_class r ON r.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = r.relnamespace
        WHERE n.nspname = current_schema() AND r.relname = 'scheduled_job_runs'
          AND c.conname = expected.name
    );
    IF problem IS NOT NULL THEN
        RAISE EXCEPTION 'v66 postflight missing constraints on scheduled_job_runs: %', problem
            USING ERRCODE = 'invalid_schema_definition';
    END IF;

    SELECT relowner INTO projects_owner
    FROM pg_class relation JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
    WHERE namespace.nspname = current_schema() AND relation.relname = 'projects';
    IF EXISTS (
        SELECT 1
        FROM pg_class relation JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
        WHERE namespace.nspname = current_schema()
          AND relation.relname = 'scheduled_job_runs'
          AND (relation.relowner IS DISTINCT FROM projects_owner OR relation.relacl IS NOT NULL)
    ) THEN
        RAISE EXCEPTION 'v66 postflight owner/ACL drift: scheduled_job_runs'
            USING ERRCODE = 'invalid_schema_definition';
    END IF;
END;
$$;

COMMIT;
