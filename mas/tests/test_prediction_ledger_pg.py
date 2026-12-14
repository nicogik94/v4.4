"""Decision ledger against PostgreSQL: the v65 migration, the real SQL, and Brier.

Runs when TEST_EVIDENCE_PG_DSN names a disposable database (CI sets it), each
test in its own schema: init.sql -> outcomes.sql -> legacy rows -> v65 (and v66
for the daily job, which TestScheduledJobRunsSql applies itself).
"""
from __future__ import annotations

import sys
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import decision_events  # noqa: E402
import prediction_ledger as pl  # noqa: E402
from tests import evidence_snapshot_pg as pg  # noqa: E402
from tests.test_prediction_ledger import TODAY, _state  # noqa: E402

V65_SQL = pg.SQL_DIR / "v65_decision_ledger_predictions.sql"
V66_SQL = pg.SQL_DIR / "v66_scheduled_job_runs.sql"


class _ConnPool:
    """The one connection, behind the pool interface api.py uses."""

    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        conn = self._conn

        class _Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


class LedgerPgTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        dsn = pg.require_dsn()
        self.dsn = dsn
        self.schema = f"ledger_{uuid.uuid4().hex[:10]}"
        self.admin = pg.connect(autocommit=True)
        self.admin.execute(f'CREATE SCHEMA "{self.schema}"')
        self.admin.execute(f'SET search_path TO "{self.schema}"')
        pg._run_script(self.admin, pg.INIT_SQL)
        pg._run_script(self.admin, pg.OUTCOMES_SQL)
        self.project_id = str(self.admin.execute("INSERT INTO projects (name) VALUES ('ledger') RETURNING id").fetchone()[0])
        # Outcomes recorded before v65 (one never resolved, one resolved), on
        # hypotheses the ledger state below does not use.
        self.admin.execute(
            "INSERT INTO outcomes (project_id, hypothesis_id, phase, predicted_probability, realized) "
            "VALUES (%s, 'H8', 'strategy', 0.7, NULL), (%s, 'H9', 'strategy', 0.4, TRUE)",
            (self.project_id, self.project_id),
        )
        pg._run_script(self.admin, V65_SQL)

    def tearDown(self):
        self.admin.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        self.admin.close()

    async def asyncSetUp(self):
        import asyncpg

        self.conn = await asyncpg.connect(self.dsn, server_settings={"search_path": self.schema})
        decision_events._reset_memory_for_tests()
        self._events_patch = patch("decision_events._get_pool", new=AsyncMock(return_value=None))
        self._events_patch.start()

    async def asyncTearDown(self):
        self._events_patch.stop()
        decision_events._reset_memory_for_tests()
        await self.conn.close()

    def _ledger_state(self):
        state = _state()
        state.project_id = self.project_id
        return state

    async def _finalize(self, state, today: date = TODAY) -> dict:
        pl.apply_prediction_ledger(
            state, today=today, now=datetime(today.year, today.month, today.day, 12, tzinfo=timezone.utc)
        )
        return await pl.sync_predictions(state, pool=self.conn)

    async def _statuses(self) -> dict[str, str]:
        rows = await self.conn.fetch("SELECT prediction_key, status FROM outcomes WHERE prediction_key IS NOT NULL")
        return {row["prediction_key"]: row["status"] for row in rows}


class TestMigration(LedgerPgTestCase):
    def test_legacy_rows_are_backfilled_from_realized(self):
        rows = dict(self.admin.execute("SELECT hypothesis_id, status FROM outcomes ORDER BY hypothesis_id").fetchall())
        self.assertEqual(rows, {"H8": "pending", "H9": "resolved"})

    def test_migration_is_rerunnable(self):
        pg._run_script(self.admin, V65_SQL)
        self.assertEqual(self.admin.execute("SELECT count(*) FROM outcomes").fetchone()[0], 2)

    def test_status_must_agree_with_realized(self):
        psycopg = pg.psycopg_module()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.admin.execute("UPDATE outcomes SET status = 'resolved' WHERE hypothesis_id = 'H8'")
        with self.assertRaises(psycopg.errors.NotNullViolation):
            self.admin.execute(
                "INSERT INTO outcomes (project_id, hypothesis_id, phase, predicted_probability, realized) "
                "VALUES (%s, 'H3', 'strategy', 0.5, TRUE)",
                (self.project_id,),
            )

    def test_a_prediction_row_must_be_complete_and_use_a_ledger_phase(self):
        psycopg = pg.psycopg_module()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.admin.execute(
                "INSERT INTO outcomes (project_id, hypothesis_id, phase, predicted_probability, status, "
                "prediction_key, due_date, metric, threshold_value, comparator, source, probability_source) "
                "VALUES (%s, 'C1', 'strategy', 0.6, 'pending', 'k', '2027-01-01', 'm', 3, '>=', "
                "'measurable_criteria', 'confidence_label')",
                (self.project_id,),
            )

    def test_manual_outcomes_stay_unique_per_hypothesis(self):
        psycopg = pg.psycopg_module()
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.admin.execute(
                "INSERT INTO outcomes (project_id, hypothesis_id, phase, predicted_probability, realized, status) "
                "VALUES (%s, 'H9', 'strategy', 0.5, TRUE, 'resolved')",
                (self.project_id,),
            )

    def test_ledger_phases_fit_every_phase_column(self):
        widths = dict(
            self.admin.execute(
                "SELECT table_name, character_maximum_length FROM information_schema.columns "
                "WHERE table_schema = %s AND column_name = 'phase' AND table_name IN ('outcomes', 'prior_snapshots')",
                (self.schema,),
            ).fetchall()
        )
        self.assertEqual(set(widths), {"outcomes", "prior_snapshots"})
        for phase in pl.LEDGER_PHASES:
            self.assertTrue(all(len(phase) <= width for width in widths.values()), phase)


class TestLedgerSql(LedgerPgTestCase):
    async def test_finalizing_twice_inserts_once(self):
        state = self._ledger_state()
        first = await self._finalize(state)
        dues = dict(await self.conn.fetch("SELECT prediction_key, due_date FROM outcomes WHERE prediction_key IS NOT NULL"))
        second = await self._finalize(state, today=date(2026, 12, 20))

        self.assertEqual((first["created"], second["created"]), (3, 0))
        self.assertEqual(
            dict(await self.conn.fetch("SELECT prediction_key, due_date FROM outcomes WHERE prediction_key IS NOT NULL")),
            dues,
        )
        row = await self.conn.fetchrow(
            "SELECT phase, probability_source, primary_decision, code_version FROM outcomes "
            "WHERE source_ref = 'strategy.measurable_criteria[id=C1]'"
        )
        self.assertEqual(
            (row["phase"], row["probability_source"], row["primary_decision"]),
            (pl.PHASE_STRATEGY_CONFIDENCE, pl.PROBABILITY_SOURCE_CONFIDENCE, True),
        )

    async def test_supersede_and_reinstate(self):
        state = self._ledger_state()
        await self._finalize(state)
        old = next(k for k, _ in (await self._statuses()).items())
        state.strategy.measurable_criteria[0].required_successes = 4
        changed = await self._finalize(state)
        self.assertEqual((changed["created"], changed["superseded"]), (1, 1))
        state.strategy.measurable_criteria[0].required_successes = 3
        back = await self._finalize(state)
        self.assertEqual((back["reinstated"], back["superseded"]), (1, 1))
        self.assertEqual(sorted((await self._statuses()).values()).count("pending"), 3)
        self.assertIn(old, await self._statuses())

    async def test_resolve_once_then_reject(self):
        state = self._ledger_state()
        await self._finalize(state)
        prediction_id = str(await self.conn.fetchval("SELECT id FROM outcomes WHERE prediction_key IS NOT NULL LIMIT 1"))
        row = await pl.resolve_prediction(self.project_id, prediction_id, realized=True, recorded_by="op", pool=self.conn)
        self.assertEqual(row["status"], pl.STATUS_RESOLVED)
        with self.assertRaises(pl.PredictionNotResolvable):
            await pl.resolve_prediction(self.project_id, prediction_id, realized=False, pool=self.conn)
        with self.assertRaises(pl.PredictionNotFound):
            await pl.resolve_prediction(self.project_id, str(uuid.uuid4()), realized=False, pool=self.conn)

    async def test_update_priors_expires_overdue_predictions(self):
        from jobs import update_priors

        state = self._ledger_state()
        await self._finalize(state)
        later = date(2027, 12, 1)
        self.assertEqual(await update_priors.expire_overdue_predictions(self.conn, dry_run=True, today=later), 3)
        self.assertEqual(set((await self._statuses()).values()), {"pending"})
        self.assertEqual(await update_priors.expire_overdue_predictions(self.conn, dry_run=False, today=later), 3)
        self.assertEqual(set((await self._statuses()).values()), {"expired"})
        self.assertEqual(
            await self.conn.fetchval("SELECT count(*) FROM outcomes WHERE status = 'expired' AND expired_at IS NOT NULL"), 3
        )

    async def test_manual_outcome_endpoint_works_on_the_migrated_schema(self):
        import api

        with patch("store._get_pool", new=AsyncMock(return_value=_ConnPool(self.conn))):
            # H8 is the legacy row left pending by the backfill: both calls take
            # the ON CONFLICT path, the first one resolving it.
            for realized in (True, False):
                await api.record_outcome(
                    self.project_id,
                    api.OutcomeRecord(hypothesis_id="H8", phase="strategy", predicted_probability=0.7, realized=realized),
                )
            # A hypothesis with no row yet takes the INSERT path.
            await api.record_outcome(
                self.project_id,
                api.OutcomeRecord(hypothesis_id="H7", phase="strategy", predicted_probability=0.3, realized=True),
            )
        rows = {
            r["hypothesis_id"]: (r["status"], r["realized"])
            for r in await self.conn.fetch("SELECT hypothesis_id, status, realized FROM outcomes")
        }
        self.assertEqual(rows["H8"], ("resolved", False))
        self.assertEqual(rows["H7"], ("resolved", True))
        self.assertEqual(len(rows), 3)


class TestThresholdUnitSql(LedgerPgTestCase):
    async def test_the_percentage_unit_is_stored_and_constrained(self):
        await self._finalize(self._ledger_state())
        units = dict(await self.conn.fetch(
            "SELECT source_ref, threshold_unit FROM outcomes WHERE prediction_key IS NOT NULL"
        ))
        self.assertEqual(units["strategy.preliminary_verdicts[id=H2]"], "%")
        self.assertEqual(units["strategy.measurable_criteria[id=C1]"], "")
        psycopg = pg.psycopg_module()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.admin.execute("UPDATE outcomes SET threshold_unit = 'pts' WHERE prediction_key IS NOT NULL")

    async def _finalize_with_cost_unit(self, unit: str) -> tuple[dict, dict]:
        from state import MeasurableCriterion

        state = self._ledger_state()
        state.strategy.measurable_criteria += [
            MeasurableCriterion(criterion_id="C3", statement="Parse-failure rate stays low", comparator="<=",
                                threshold_value=1, threshold_unit="%", due="2027-01-15"),
            MeasurableCriterion(criterion_id="C4", statement="Mean run cost stays under the ceiling", comparator="<",
                                threshold_value=4.31, threshold_unit=unit, due="2027-01-15"),
        ]
        result = await self._finalize(state)
        rows = {row["source_ref"]: row for row in await self.conn.fetch(
            "SELECT source_ref, metric, comparator, threshold_value, threshold_unit, due_date "
            "FROM outcomes WHERE prediction_key IS NOT NULL"
        )}
        return result, rows

    async def test_a_structured_criterion_is_stored_and_a_non_percent_unit_moves_to_the_metric(self):
        # Until pilot run 2 a "USD" criterion never reached the table. The
        # table still stores only "" and "%", so the unit now travels in the
        # metric text and the value is stored as written.
        result, rows = await self._finalize_with_cost_unit("USD")

        self.assertEqual(result["status"], "persisted")
        c3 = rows["strategy.measurable_criteria[id=C3]"]
        self.assertEqual((c3["comparator"], float(c3["threshold_value"]), c3["threshold_unit"], c3["due_date"]),
                         ("<=", 1.0, "%", date(2027, 1, 15)))
        c4 = rows["strategy.measurable_criteria[id=C4]"]
        self.assertEqual((c4["comparator"], float(c4["threshold_value"]), c4["threshold_unit"], c4["due_date"]),
                         ("<", 4.31, "", date(2027, 1, 15)))
        self.assertEqual(c4["metric"], "Mean run cost stays under the ceiling (unit: USD)")

    async def test_a_percent_like_unit_never_reaches_the_table(self):
        result, rows = await self._finalize_with_cost_unit("percent")

        self.assertEqual(result["status"], "persisted")
        self.assertIn("strategy.measurable_criteria[id=C3]", rows)
        self.assertNotIn("strategy.measurable_criteria[id=C4]", rows)

    def test_legacy_rows_get_an_empty_unit(self):
        units = {row[0] for row in self.admin.execute("SELECT threshold_unit FROM outcomes WHERE prediction_key IS NULL")}
        self.assertEqual(units, {""})


class TestReviewFindingsSql(LedgerPgTestCase):
    async def test_a_changed_review_date_refreshes_pending_rows_only_once(self):
        state = self._ledger_state()
        await self._finalize(state)
        state.strategy.review_date = "2027-06-01"
        changed = await self._finalize(state)
        again = await self._finalize(state)
        self.assertEqual((changed["created"], changed["updated"]), (0, 3))
        self.assertEqual((again["created"], again["updated"]), (0, 0))
        dues = {r["due_date"] for r in await self.conn.fetch(
            "SELECT due_date FROM outcomes WHERE prediction_key IS NOT NULL")}
        self.assertEqual(dues, {date(2027, 6, 1)})

    async def test_withdraw_supersedes_every_pending_row(self):
        state = self._ledger_state()
        await self._finalize(state)
        result = await pl.withdraw_predictions(state, reason="strategy_rerun", pool=self.conn)
        self.assertEqual(result, {"status": "withdrawn", "superseded": 3})
        self.assertEqual(set((await self._statuses()).values()), {"superseded"})

    async def test_a_hypothesis_tracked_by_a_prediction_refuses_a_manual_outcome(self):
        import api
        from fastapi import HTTPException

        state = self._ledger_state()
        await self._finalize(state)  # creates the H2 prediction (and C2, citing H1)
        with patch("store._get_pool", new=AsyncMock(return_value=_ConnPool(self.conn))):
            with self.assertRaises(HTTPException) as raised:
                await api.record_outcome(
                    self.project_id,
                    api.OutcomeRecord(hypothesis_id="H2", phase="strategy", predicted_probability=0.7, realized=True),
                )
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(await self.conn.fetchval(
            "SELECT count(*) FROM outcomes WHERE hypothesis_id = 'H2' AND prediction_key IS NULL"), 0)

    async def test_a_manually_resolved_hypothesis_is_not_predicted_again(self):
        # Legacy H2 row: resolved by hand before the ledger existed.
        await self.conn.execute(
            "INSERT INTO outcomes (project_id, hypothesis_id, phase, predicted_probability, realized, status) "
            "VALUES ($1::uuid, 'H2', 'strategy', 0.7, FALSE, 'resolved') "
            "ON CONFLICT (project_id, hypothesis_id) WHERE prediction_key IS NULL DO NOTHING",
            self.project_id,
        )
        state = self._ledger_state()
        result = await self._finalize(state)
        self.assertEqual(result["created"], 2)
        self.assertEqual(len(result["skipped_manually_resolved"]), 1)
        self.assertEqual(await self.conn.fetchval(
            "SELECT count(*) FROM outcomes WHERE hypothesis_id = 'H2' AND prediction_key IS NOT NULL"), 0)


class TestExpiredAndUpdatedSql(LedgerPgTestCase):
    async def test_expired_then_resolved_counts_in_brier(self):
        from jobs import update_priors

        await self.conn.execute("DELETE FROM outcomes")
        state = self._ledger_state()
        await self._finalize(state)
        await update_priors.expire_overdue_predictions(self.conn, dry_run=False, today=date(2027, 12, 1))
        view = await self.conn.fetchrow("SELECT n_resolved, mean_brier FROM calibration_deltas WHERE project_id = $1::uuid",
                                        self.project_id)
        self.assertEqual((view["n_resolved"], view["mean_brier"]), (0, None))  # expired: not counted

        h2 = str(await self.conn.fetchval("SELECT id FROM outcomes WHERE source_ref = 'strategy.preliminary_verdicts[id=H2]'"))
        row = await pl.resolve_prediction(self.project_id, h2, realized=True, recorded_by="op", pool=self.conn)
        self.assertEqual(row["status"], "resolved")
        stored = await self.conn.fetchrow("SELECT resolution_date, expired_at FROM outcomes WHERE id = $1::uuid", h2)
        self.assertIsNotNone(stored["resolution_date"])
        self.assertIsNotNone(stored["expired_at"])

        view = await self.conn.fetchrow("SELECT n_resolved, mean_brier FROM calibration_deltas WHERE project_id = $1::uuid",
                                        self.project_id)
        self.assertEqual(view["n_resolved"], 1)
        self.assertAlmostEqual(view["mean_brier"], (0.70 - 1.0) ** 2, places=9)
        by_phase = await update_priors.fetch_resolved_by_phase(self.conn, 90)
        self.assertEqual({k: [(p.predicted_probability, p.realized) for p in v] for k, v in by_phase.items()},
                         {pl.PHASE_HYPOTHESIS: [(0.70, True)]})
        with self.assertRaises(pl.PredictionNotResolvable):
            await pl.resolve_prediction(self.project_id, h2, realized=False, pool=self.conn)

    async def test_updated_event_carries_previous_and_new_values(self):
        state = self._ledger_state()
        await self._finalize(state)
        state.strategy.review_date = "2027-06-01"
        state.strategy.confidence = "High"
        await self._finalize(state)
        events = {
            e["payload"]["criterion_id"]: e["payload"]
            for e in decision_events._mem_events.get(self.project_id, [])
            if e["event_type"] == "prediction.updated"
        }
        self.assertEqual(events["C1"]["previous"], {"predicted_probability": 0.60, "due_date": "2027-03-01"})
        self.assertEqual(events["C1"]["new"], {"predicted_probability": 0.75, "due_date": "2027-06-01"})


class TestBrier(LedgerPgTestCase):
    """Brier reads resolved predictions and ignores pending, expired and superseded."""

    async def test_brier_uses_resolved_predictions_only(self):
        from jobs import update_priors

        # Drop the legacy rows so the expected numbers are the ledger's alone.
        await self.conn.execute("DELETE FROM outcomes")
        state = self._ledger_state()
        await self._finalize(state)
        rows = {
            r["source_ref"]: str(r["id"])
            for r in await self.conn.fetch("SELECT id, source_ref FROM outcomes WHERE prediction_key IS NOT NULL")
        }
        # C1 (p=0.60, confidence label) met; H2 (p=0.70, posterior) not met.
        await pl.resolve_prediction(self.project_id, rows["strategy.measurable_criteria[id=C1]"], realized=True, pool=self.conn)
        await pl.resolve_prediction(self.project_id, rows["strategy.preliminary_verdicts[id=H2]"], realized=False, pool=self.conn)
        # C2 (p=0.60) stays pending. Add an expired and a superseded row that
        # would move the score if they were read.
        for status, key in (("expired", "k-expired"), ("superseded", "k-superseded")):
            await self.conn.execute(
                "INSERT INTO outcomes (project_id, hypothesis_id, phase, predicted_probability, status, prediction_key, "
                "due_date, metric, threshold_value, comparator, source, probability_source) "
                "VALUES ($1::uuid, 'H9', 'ledger:hypothesis', 0.95, $2, $3, '2026-01-01', 'm', 1, '>=', 'hypothesis', "
                "'hypothesis_posterior')",
                self.project_id, status, key,
            )

        view = await self.conn.fetchrow("SELECT * FROM calibration_deltas WHERE project_id = $1::uuid", self.project_id)
        expected = ((0.60 - 1.0) ** 2 + (0.70 - 0.0) ** 2) / 2  # 0.325
        self.assertAlmostEqual(view["mean_brier"], expected, places=9)
        self.assertEqual((view["n_resolved"], view["n_predictions"]), (2, 4))  # superseded is not counted

        by_phase = await update_priors.fetch_resolved_by_phase(self.conn, 90)
        self.assertEqual(
            {phase: [(p.predicted_probability, p.realized) for p in preds] for phase, preds in by_phase.items()},
            {pl.PHASE_STRATEGY_CONFIDENCE: [(0.60, True)], pl.PHASE_HYPOTHESIS: [(0.70, False)]},
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)


class _V66Mixin:
    def _apply_v66(self):
        pg._run_script(self.admin, V66_SQL)


class TestV66ScheduledJobRunsMigration(_V66Mixin, LedgerPgTestCase):
    """v66: the daily job's run record table, its constraints and ownership."""

    def test_v66_is_rerunnable_and_rejects_a_different_table(self):
        self._apply_v66()
        self._apply_v66()
        self.admin.execute("DROP TABLE scheduled_job_runs")
        self.admin.execute("CREATE TABLE scheduled_job_runs (job_name TEXT PRIMARY KEY)")
        with self.assertRaises(Exception) as raised:
            self._apply_v66()
        self.admin.execute("ROLLBACK")  # the script's own transaction is left aborted
        self.assertIn("v66 postflight", str(raised.exception))

    def test_v66_constraints_hold(self):
        psycopg = pg.psycopg_module()
        self._apply_v66()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.admin.execute("INSERT INTO scheduled_job_runs (job_name, last_status) VALUES ('j', 'done')")
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.admin.execute(
                "INSERT INTO scheduled_job_runs (job_name, last_status, last_succeeded_at) VALUES ('j', 'succeeded', NOW())"
            )

    def test_v66_ownership_follows_v64_and_the_runtime_owner_reads_and_writes(self):
        """Production ownership: projects and the schema belong to the migration
        owner, which core MAS also uses at runtime; v66 run as that role gives
        it the table with no ACL, and no other role gets access."""
        psycopg = pg.psycopg_module()
        harness = pg.ensure_external_role_prerequisites(self.admin)
        harness.bind_schema(self.schema)
        self.admin.execute(
            psycopg.sql.SQL("ALTER SCHEMA {} OWNER TO {}").format(
                psycopg.sql.Identifier(self.schema), psycopg.sql.Identifier(pg.MIGRATION_OWNER))
        )
        self.admin.execute(
            psycopg.sql.SQL("ALTER TABLE {}.projects OWNER TO {}").format(
                psycopg.sql.Identifier(self.schema), psycopg.sql.Identifier(pg.MIGRATION_OWNER))
        )
        with harness.migration_connection(self.schema) as owner:
            pg._run_script(owner, V66_SQL)
            owner.execute("INSERT INTO scheduled_job_runs (job_name, last_status, run_count) VALUES ('j', 'running', 1)")
            owner.execute("UPDATE scheduled_job_runs SET last_status = 'failed', failure_count = 1 WHERE job_name = 'j'")
            self.assertEqual(owner.execute("SELECT last_status FROM scheduled_job_runs").fetchone()[0], "failed")
        owner_name, acl = self.admin.execute(
            "SELECT pg_get_userbyid(relowner), relacl FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relname = 'scheduled_job_runs'", (self.schema,)
        ).fetchone()
        self.assertEqual((owner_name, acl), (pg.MIGRATION_OWNER, None))
        # Even with USAGE on the schema, another login role reaches nothing:
        # the table itself grants no one but its owner.
        self.admin.execute(
            psycopg.sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                psycopg.sql.Identifier(self.schema), psycopg.sql.Identifier(pg.RUNTIME_ROLE))
        )
        with harness.runtime_connection(self.schema) as other_role:
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                other_role.execute("SELECT * FROM scheduled_job_runs")

    def test_v66_run_by_a_role_that_does_not_own_projects_fails(self):
        psycopg = pg.psycopg_module()
        harness = pg.ensure_external_role_prerequisites(self.admin)
        harness.bind_schema(self.schema)
        self.admin.execute(
            psycopg.sql.SQL("ALTER TABLE {}.projects OWNER TO {}").format(
                psycopg.sql.Identifier(self.schema), psycopg.sql.Identifier(pg.MIGRATION_OWNER))
        )
        with self.assertRaises(Exception) as raised:
            self._apply_v66()  # as the superuser: the table would not belong to projects' owner
        self.admin.execute("ROLLBACK")
        self.assertIn("owner/ACL drift", str(raised.exception))
        self.assertIsNone(self.admin.execute("SELECT to_regclass('scheduled_job_runs')").fetchone()[0])


class TestScheduledJobRunsSql(_V66Mixin, LedgerPgTestCase):
    """The daily job's lock, run record and real job on Postgres."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        import asyncpg

        self.pool = await asyncpg.create_pool(
            self.dsn, min_size=1, max_size=2, server_settings={"search_path": self.schema}
        )

    async def asyncTearDown(self):
        await self.pool.close()
        await super().asyncTearDown()

    async def _lock_is_free(self) -> bool:
        import ledger_scheduler as ls

        free = await self.conn.fetchval("SELECT pg_try_advisory_lock($1)", ls.LOCK_KEY)
        if free:
            await self.conn.fetchval("SELECT pg_advisory_unlock($1)", ls.LOCK_KEY)
        return free

    def _get_pool(self):
        return AsyncMock(return_value=self.pool)

    async def test_the_daily_run_expires_records_and_does_not_repeat(self):
        import ledger_scheduler as ls

        self._apply_v66()
        await self._finalize(self._ledger_state())
        later = date(2027, 12, 1)

        first = await ls.run_once(today=later, get_pool=self._get_pool())
        again = await ls.run_once(today=later, get_pool=self._get_pool())
        self.assertEqual(first["status"], ls.STATUS_SUCCEEDED)
        self.assertEqual(first["result"]["expired"], 3)
        self.assertEqual(again["status"], ls.STATUS_ALREADY_RAN)
        self.assertEqual(set((await self._statuses()).values()), {"expired"})
        expired_events = [e for e in decision_events._mem_events.get(self.project_id, [])
                          if e["event_type"] == "prediction.expired"]
        self.assertEqual(len(expired_events), 3)
        row = await self.conn.fetchrow("SELECT * FROM scheduled_job_runs WHERE job_name = $1", ls.JOB_NAME)
        self.assertEqual((row["last_status"], row["last_succeeded_on"], row["run_count"], row["failure_count"]),
                         ("succeeded", later, 1, 0))
        self.assertTrue(await self._lock_is_free())

    async def test_a_new_day_catches_up(self):
        import ledger_scheduler as ls

        self._apply_v66()
        await self.conn.execute(
            "INSERT INTO scheduled_job_runs (job_name, last_status, last_succeeded_at, last_succeeded_on, run_count) "
            "VALUES ($1, 'succeeded', NOW() - INTERVAL '2 days', $2, 4)",
            ls.JOB_NAME, TODAY - timedelta(days=2),
        )
        result = await ls.run_once(today=TODAY, get_pool=self._get_pool())
        self.assertEqual(result["status"], ls.STATUS_SUCCEEDED)
        row = await self.conn.fetchrow("SELECT run_count, last_succeeded_on FROM scheduled_job_runs")
        self.assertEqual((row["run_count"], row["last_succeeded_on"]), (5, TODAY))

    async def test_a_held_lock_makes_the_run_skip(self):
        import asyncpg
        import ledger_scheduler as ls

        self._apply_v66()
        other = await asyncpg.connect(self.dsn, server_settings={"search_path": self.schema})
        try:
            self.assertTrue(await other.fetchval("SELECT pg_try_advisory_lock($1)", ls.LOCK_KEY))
            skipped = await ls.run_once(today=TODAY, get_pool=self._get_pool())
            self.assertEqual(skipped["status"], ls.STATUS_LOCKED)
            self.assertEqual(await self.conn.fetchval("SELECT count(*) FROM scheduled_job_runs"), 0)
            await other.fetchval("SELECT pg_advisory_unlock($1)", ls.LOCK_KEY)
            self.assertEqual((await ls.run_once(today=TODAY, get_pool=self._get_pool()))["status"],
                             ls.STATUS_SUCCEEDED)
        finally:
            await other.close()

    async def test_after_a_failing_job_the_pooled_connection_holds_no_lock(self):
        import ledger_scheduler as ls

        self._apply_v66()

        async def failing_job(conn, today):
            raise RuntimeError("boom")

        result = await ls.run_once(today=TODAY, get_pool=self._get_pool(), job=failing_job)
        self.assertEqual(result["status"], ls.STATUS_FAILED)
        row = await self.conn.fetchrow("SELECT last_status, last_error, failure_count, last_succeeded_on "
                                       "FROM scheduled_job_runs")
        self.assertEqual((row["last_status"], row["failure_count"], row["last_succeeded_on"]), ("failed", 1, None))
        self.assertIn("boom", row["last_error"])
        # Every connection now in the pool, and every other session, sees the lock free.
        async with self.pool.acquire() as pooled:
            held = await pooled.fetchval(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
            )
            self.assertEqual(held, 0)
        self.assertTrue(await self._lock_is_free())


class TestDueSummarySql(LedgerPgTestCase):

    async def test_due_summary_counts_on_the_real_schema(self):
        await self._finalize(self._ledger_state())
        later = date(2027, 12, 1)
        self.assertEqual((await pl.due_summary(today=later, pool=self.conn))["overdue"], 3)
        await pl.expire_overdue_predictions(today=later, pool=self.conn)
        summary = await pl.due_summary(today=later, pool=self.conn)
        self.assertEqual((summary["overdue"], summary["expired"], summary["due"]), (0, 3, 3))
        self.assertEqual(summary["projects"][0]["project_id"], self.project_id)
