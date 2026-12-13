-- v65 — Decision ledger, stages 1 and 2: verifiable predictions as pending outcomes
-- Run after sql/outcomes.sql. Additive and re-runnable; provider-independent.
--
-- A prediction derived deterministically at report finalization
-- (mas/prediction_ledger.py) is stored as an outcomes row with a non-NULL
-- prediction_key and a lifecycle status. A manually recorded outcome (the
-- original POST /projects/{id}/outcomes path) keeps prediction_key NULL.
--
-- Calibration is unchanged by design: calibration_deltas and
-- jobs/update_priors.py only read rows with realized IS NOT NULL, and the
-- coherence constraint below makes that exactly the resolved rows. Pending,
-- expired and superseded predictions never enter a Brier score.
--
-- Prediction rows use phase 'ledger:hypothesis' or 'ledger:strategy_confidence'.
-- priors.get_prior_hint() reads prior_snapshots by real phase name, so the
-- snapshots update_priors computes for these phases are never injected into a
-- phase prompt. Both values fit VARCHAR(50) in outcomes and prior_snapshots.

BEGIN;

-- Lifecycle status. Existing rows are backfilled from realized before the
-- column becomes NOT NULL: a legacy outcome with realized NULL is unresolved,
-- so it becomes 'pending', never 'resolved'. There is no column default; every
-- writer states the status it means.
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS status VARCHAR(16);
UPDATE outcomes
SET status = CASE WHEN realized IS NULL THEN 'pending' ELSE 'resolved' END
WHERE status IS NULL;
ALTER TABLE outcomes ALTER COLUMN status SET NOT NULL;

ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS prediction_key TEXT;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS due_date DATE;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS metric TEXT;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS threshold_value DOUBLE PRECISION;
-- The threshold's unit ('%' or none): "> 40%" and "> 40" are different conditions.
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS threshold_unit VARCHAR(8) NOT NULL DEFAULT '';
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS comparator VARCHAR(2);
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS source VARCHAR(40);
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS source_ref TEXT;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT '';
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS decision_id TEXT;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS criterion_id TEXT;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS primary_decision BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS probability_source VARCHAR(32);
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS code_version VARCHAR(50);
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS git_sha VARCHAR(40);
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS git_sha_status VARCHAR(16);
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS expired_at TIMESTAMPTZ;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS superseded_at TIMESTAMPTZ;

ALTER TABLE outcomes DROP CONSTRAINT IF EXISTS outcomes_status_valid;
ALTER TABLE outcomes ADD CONSTRAINT outcomes_status_valid
    CHECK (status IN ('pending', 'resolved', 'expired', 'superseded'));

-- resolved <=> realized IS NOT NULL. This is what keeps every Brier reader,
-- which filters on realized, reading resolved rows and nothing else.
ALTER TABLE outcomes DROP CONSTRAINT IF EXISTS outcomes_status_realized_coherent;
ALTER TABLE outcomes ADD CONSTRAINT outcomes_status_realized_coherent
    CHECK ((status = 'resolved') = (realized IS NOT NULL));

ALTER TABLE outcomes DROP CONSTRAINT IF EXISTS outcomes_comparator_valid;
ALTER TABLE outcomes ADD CONSTRAINT outcomes_comparator_valid
    CHECK (comparator IS NULL OR comparator IN ('>=', '<=', '>', '<', '='));

ALTER TABLE outcomes DROP CONSTRAINT IF EXISTS outcomes_threshold_unit_valid;
ALTER TABLE outcomes ADD CONSTRAINT outcomes_threshold_unit_valid
    CHECK (threshold_unit IN ('', '%'));

ALTER TABLE outcomes DROP CONSTRAINT IF EXISTS outcomes_probability_source_valid;
ALTER TABLE outcomes ADD CONSTRAINT outcomes_probability_source_valid
    CHECK (probability_source IS NULL
           OR probability_source IN ('hypothesis_posterior', 'confidence_label'));

-- A prediction row is complete, bounded, and isolated from the prompt priors.
ALTER TABLE outcomes DROP CONSTRAINT IF EXISTS outcomes_prediction_complete;
ALTER TABLE outcomes ADD CONSTRAINT outcomes_prediction_complete
    CHECK (
        prediction_key IS NULL
        OR (
            due_date IS NOT NULL
            AND metric IS NOT NULL AND metric <> ''
            AND threshold_value IS NOT NULL
            AND comparator IS NOT NULL
            AND source IS NOT NULL
            AND probability_source IS NOT NULL
            AND phase IN ('ledger:hypothesis', 'ledger:strategy_confidence')
            AND predicted_probability BETWEEN 0.05 AND 0.95
        )
    );

-- One manual outcome per (project, hypothesis), as before; one row per
-- prediction key. A non-partial index would make two criterion predictions
-- of one project collide on hypothesis_id.
DROP INDEX IF EXISTS idx_outcomes_unique;
CREATE UNIQUE INDEX IF NOT EXISTS idx_outcomes_unique_legacy
    ON outcomes(project_id, hypothesis_id) WHERE prediction_key IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_outcomes_unique_prediction
    ON outcomes(project_id, prediction_key) WHERE prediction_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_outcomes_pending_due
    ON outcomes(due_date) WHERE status = 'pending' AND prediction_key IS NOT NULL;

-- Same columns as outcomes.sql; n_predictions no longer counts predictions a
-- later finalization superseded. Every Brier column still reads resolved rows
-- only (realized IS NOT NULL).
CREATE OR REPLACE VIEW calibration_deltas AS
SELECT
    p.id AS project_id,
    p.name,
    p.completed_at,
    COUNT(o.id) FILTER (WHERE o.status IS DISTINCT FROM 'superseded') AS n_predictions,
    COUNT(o.id) FILTER (WHERE o.realized IS NOT NULL) AS n_resolved,
    AVG(
        CASE
            WHEN o.realized IS NOT NULL
            THEN POWER(o.predicted_probability - CASE WHEN o.realized THEN 1.0 ELSE 0.0 END, 2)
            ELSE NULL
        END
    ) AS mean_brier,
    AVG(o.predicted_probability) FILTER (WHERE o.realized IS NOT NULL) AS mean_predicted,
    AVG(CASE WHEN o.realized THEN 1.0 ELSE 0.0 END) FILTER (WHERE o.realized IS NOT NULL) AS mean_realized,
    AVG(o.predicted_probability) FILTER (WHERE o.realized IS NOT NULL)
      - AVG(CASE WHEN o.realized THEN 1.0 ELSE 0.0 END) FILTER (WHERE o.realized IS NOT NULL)
      AS calibration_delta
FROM projects p
LEFT JOIN outcomes o ON o.project_id = p.id
GROUP BY p.id, p.name, p.completed_at;

COMMIT;
