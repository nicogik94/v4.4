"""Decision ledger stages 1 and 2: derivation, validation and lifecycle.

Everything here is offline: the repository runs on its in-memory backend
(store._get_pool is patched to None). The SQL itself, the v65 migration and the
Brier readers are exercised against PostgreSQL in test_prediction_ledger_pg.py.
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import decision_events  # noqa: E402
import prediction_ledger as pl  # noqa: E402
from delivery_readiness import build_delivery_review_readiness  # noqa: E402
from state import (  # noqa: E402
    Hypothesis,
    MeasurableCriterion,
    MonitorCanary,
    MonitorOODASchedule,
    MonitorOutput,
    MonitorScheduleItem,
    PreliminaryVerdict,
    ProjectState,
    StrategyOutput,
    Verdict,
)

TODAY = date(2026, 12, 12)
STRATEGY_DONE = "2026-12-01T10:00:00"


def _state(**strategy_overrides) -> ProjectState:
    state = ProjectState(project_id="ledger-project", project_name="Ledger", brief="Decide on a paid pilot.")
    state.phase_run_completed_at["strategy"] = STRATEGY_DONE
    state.hypotheses = [
        Hypothesis(id="H1", text="Budget exists", signal="Interviews confirming budget", alpha=6, beta=4,
                   confirm=">=2", evoi="high"),
        Hypothesis(id="H2", text="Editors adopt weekly", signal="Weekly active editors", alpha=7, beta=3,
                   confirm=">40%", evoi="medium"),
    ]
    strategy = {
        "preliminary_verdicts": [
            PreliminaryVerdict(id="H1", verdict=Verdict.LIKELY_CONFIRMED),
            PreliminaryVerdict(id="H2", verdict=Verdict.NEEDS_MONITORING),
        ],
        "executive_strategy": "Run a bounded paid pilot.",
        "success_metrics": ["3/5 pilot accounts sign"],
        "review_date": "Day 90",
        "confidence": "Medium",
        "measurable_criteria": [
            MeasurableCriterion(criterion_id="C1", statement="3 of 5 pilot accounts sign a paid order",
                                required_successes=3, population=5, hard_gate=True),
            MeasurableCriterion(criterion_id="C2", statement="H1: 2 of 4 interviews confirm budget",
                                required_successes=2, population=4),
        ],
    }
    strategy.update(strategy_overrides)
    state.strategy = StrategyOutput(**strategy)
    state.monitor = MonitorOutput(
        ooda_schedule=MonitorOODASchedule(
            weekly=[MonitorScheduleItem(metric="Weekly active editors", owner="Head of editorial", source="CMS")]
        ),
        canaries=[MonitorCanary(signal="Weekly active editors", direction="up", window="30d", meaning="adoption")],
    )
    return state


def _derive(state: ProjectState, today: date = TODAY) -> dict:
    return pl.derive_predictions(state, today=today, now=datetime(today.year, today.month, today.day, 12, tzinfo=timezone.utc))


def _by_ref(ledger: dict, key: str) -> dict:
    for item in ledger["predictions"] + ledger["rejected"]:
        if item["source_ref"] == key:
            return item
    raise AssertionError(f"{key} not derived")


def _reasons(ledger: dict, source_ref: str) -> list[str]:
    return _by_ref(ledger, source_ref).get("reasons", [])


class TestDerivation(unittest.TestCase):
    def test_reference_state_yields_three_valid_predictions_and_explains_the_rejected_canary(self):
        ledger = _derive(_state())

        self.assertEqual(
            [p["source_ref"] for p in ledger["predictions"]],
            ["strategy.measurable_criteria[id=C1]", "strategy.measurable_criteria[id=C2]", "strategy.preliminary_verdicts[id=H2]"],
        )
        c1, c2, h2 = ledger["predictions"]
        self.assertEqual((c1["comparator"], c1["threshold_value"], c1["due_date"]), (">=", 3.0, "2027-03-01"))
        self.assertEqual((c1["predicted_probability"], c1["probability_source"], c1["phase"]),
                         (0.60, pl.PROBABILITY_SOURCE_CONFIDENCE, pl.PHASE_STRATEGY_CONFIDENCE))
        self.assertTrue(c1["primary_decision"])
        self.assertEqual((c2["hypothesis_id"], c2["predicted_probability"], c2["phase"]),
                         ("H1", 0.6, pl.PHASE_HYPOTHESIS))
        self.assertEqual((h2["metric"], h2["comparator"], h2["threshold_value"], h2["owner"]),
                         ("Weekly active editors", ">", 40.0, "Head of editorial"))
        self.assertEqual((h2["predicted_probability"], h2["phase"], h2["primary_decision"]),
                         (0.7, pl.PHASE_HYPOTHESIS, False))
        self.assertEqual(_reasons(ledger, "monitor.canaries[0]"),
                         [pl.REASON_MISSING_THRESHOLD, pl.REASON_MISSING_PROBABILITY])
        self.assertEqual(ledger["warnings"], [])
        self.assertEqual(len({p["decision_id"] for p in ledger["predictions"]}), 1)

    def test_success_metrics_are_read_only_without_measurable_criteria(self):
        with_criteria = _derive(_state())
        self.assertFalse(any(p["source"] == pl.SOURCE_SUCCESS_METRIC for p in with_criteria["predictions"]))

        legacy = _derive(_state(measurable_criteria=[]))
        metric = _by_ref(legacy, "strategy.success_metrics[0]")
        self.assertEqual((metric["comparator"], metric["threshold_value"], metric["primary_decision"]), (">=", 3.0, True))

    def test_circuit_breakers_are_not_a_source(self):
        from state import MonitorCircuitBreaker

        state = _state()
        state.monitor.circuit_breakers = [MonitorCircuitBreaker(strategy_ref="S1", trip="CTR < 2%", reset="2 weeks")]
        ledger = _derive(state)
        refs = [item["source_ref"] for item in ledger["predictions"] + ledger["rejected"]]
        self.assertFalse(any("circuit_breakers" in ref for ref in refs))

    def test_verified_canary_threshold_is_read_but_a_canary_still_has_no_probability(self):
        from state import ThresholdProvenance

        state = _state()
        state.monitor.canaries[0].threshold_provenance = ThresholdProvenance(
            provenance_class="operator_stated", operator_reference="COO, kickoff", threshold_value=25
        )
        canary = _by_ref(_derive(state), "monitor.canaries[0]")
        self.assertEqual((canary["threshold_value"], canary["comparator"], canary["due_date"]), (25.0, ">=", "2026-12-31"))
        self.assertEqual(canary["reasons"], [pl.REASON_MISSING_PROBABILITY])


class TestValidationRules(unittest.TestCase):
    """Each rule, with a case that fails it."""

    def test_due_date_in_the_past_fails(self):
        ledger = _derive(_state(review_date="2026-06-01"))
        self.assertIn(pl.REASON_DUE_DATE_NOT_FUTURE, _reasons(ledger, "strategy.measurable_criteria[id=C1]"))

    def test_due_date_today_is_not_future(self):
        ledger = _derive(_state(review_date="2026-12-12"))
        self.assertIn(pl.REASON_DUE_DATE_NOT_FUTURE, _reasons(ledger, "strategy.measurable_criteria[id=C1]"))

    def test_missing_unreadable_and_unanchored_due_dates_fail(self):
        self.assertIn(pl.REASON_MISSING_DUE_DATE, _reasons(_derive(_state(review_date="")), "strategy.measurable_criteria[id=C1]"))
        self.assertIn(pl.REASON_UNREADABLE_DUE_DATE,
                      _reasons(_derive(_state(review_date="end of Q2")), "strategy.measurable_criteria[id=C1]"))
        state = _state()
        state.phase_run_completed_at.pop("strategy")
        self.assertIn(pl.REASON_NO_ANCHOR, _reasons(_derive(state), "strategy.measurable_criteria[id=C1]"))

    def test_relative_horizons_read_whole_field_only(self):
        anchor = datetime(2026, 12, 1, 10)
        self.assertEqual(pl.parse_due_date("Day 30", anchor), (date(2026, 12, 31), ""))
        self.assertEqual(pl.parse_due_date("6 weeks", anchor), (date(2027, 1, 12), ""))
        self.assertEqual(pl.parse_due_date("Día 10", anchor), (date(2026, 12, 11), ""))
        self.assertEqual(pl.parse_due_date("3 meses", anchor), (date(2027, 3, 1), ""))
        self.assertEqual(pl.parse_due_date("30", anchor), (None, pl.REASON_UNREADABLE_DUE_DATE))
        self.assertEqual(pl.parse_due_date("about 30 days", anchor), (None, pl.REASON_UNREADABLE_DUE_DATE))
        self.assertEqual(pl.parse_due_date("2027-02-30", anchor), (None, pl.REASON_UNREADABLE_DUE_DATE))

    def test_missing_metric_fails(self):
        criteria = [MeasurableCriterion(criterion_id="C1", statement="", required_successes=3, population=5)]
        self.assertIn(pl.REASON_MISSING_METRIC,
                      _reasons(_derive(_state(measurable_criteria=criteria)), "strategy.measurable_criteria[id=C1]"))

    def test_missing_threshold_fails(self):
        criteria = [MeasurableCriterion(criterion_id="C1", statement="Pilot accounts sign", population=5)]
        reasons = _reasons(_derive(_state(measurable_criteria=criteria)), "strategy.measurable_criteria[id=C1]")
        self.assertIn(pl.REASON_MISSING_THRESHOLD, reasons)
        self.assertIn(pl.REASON_MISSING_COMPARATOR, reasons)

    def test_prose_confirm_value_gives_no_threshold(self):
        state = _state()
        state.hypotheses[1].confirm = "editors up 15%"
        self.assertIn(pl.REASON_MISSING_THRESHOLD, _reasons(_derive(state), "strategy.preliminary_verdicts[id=H2]"))

    def test_probability_above_the_range_fails(self):
        state = _state()
        state.hypotheses[1].alpha, state.hypotheses[1].beta = 19.5, 0.5  # 0.975
        self.assertIn(pl.REASON_PROBABILITY_OUT_OF_RANGE, _reasons(_derive(state), "strategy.preliminary_verdicts[id=H2]"))

    def test_probability_below_the_range_fails(self):
        state = _state()
        state.hypotheses[1].alpha, state.hypotheses[1].beta = 1, 39  # 0.025
        self.assertIn(pl.REASON_PROBABILITY_OUT_OF_RANGE, _reasons(_derive(state), "strategy.preliminary_verdicts[id=H2]"))

    def test_range_bounds_are_inclusive(self):
        state = _state()
        state.hypotheses[1].alpha, state.hypotheses[1].beta = 19, 1  # exactly 0.95
        self.assertIn("strategy.preliminary_verdicts[id=H2]", [p["source_ref"] for p in _derive(state)["predictions"]])

    def test_missing_probability_fails(self):
        ledger = _derive(_state(confidence=""))
        self.assertIn(pl.REASON_MISSING_PROBABILITY, _reasons(ledger, "strategy.measurable_criteria[id=C1]"))
        # A criterion citing a hypothesis still has one.
        self.assertIn("strategy.measurable_criteria[id=C2]", [p["source_ref"] for p in ledger["predictions"]])

    def test_unknown_or_ambiguous_hypothesis_reference_fails(self):
        criteria = [
            MeasurableCriterion(criterion_id="C1", statement="H9: 3 of 5 sign", required_successes=3, population=5),
            MeasurableCriterion(criterion_id="C2", statement="H1 and H2: 3 of 5 sign", required_successes=3, population=5),
        ]
        ledger = _derive(_state(measurable_criteria=criteria))
        self.assertEqual(_reasons(ledger, "strategy.measurable_criteria[id=C1]"), [pl.REASON_UNRESOLVED_HYPOTHESIS])
        self.assertEqual(_reasons(ledger, "strategy.measurable_criteria[id=C2]"), [pl.REASON_UNRESOLVED_HYPOTHESIS])

    def test_impossible_criterion_fails(self):
        criteria = [MeasurableCriterion(criterion_id="C1", statement="9 of 6 sign", required_successes=9, population=6)]
        self.assertIn(pl.REASON_CRITERION_IMPOSSIBLE,
                      _reasons(_derive(_state(measurable_criteria=criteria)), "strategy.measurable_criteria[id=C1]"))

    def test_at_most_five_predictions_primary_first(self):
        criteria = [
            MeasurableCriterion(criterion_id=f"C{i}", statement=f"{i} of 9 accounts sign", required_successes=i, population=9)
            for i in range(1, 8)
        ]
        ledger = _derive(_state(measurable_criteria=criteria))
        self.assertEqual(len(ledger["predictions"]), pl.MAX_PREDICTIONS_PER_FINALIZATION)
        self.assertTrue(all(p["primary_decision"] for p in ledger["predictions"]))
        over = [r for r in ledger["rejected"] if r["reasons"] == [pl.REASON_OVER_LIMIT]]
        self.assertEqual(len(over), 3)  # C6, C7 and the H2 prediction

    def test_hard_gate_criteria_come_first(self):
        criteria = [
            MeasurableCriterion(criterion_id="A", statement="1 of 9 sign", required_successes=1, population=9),
            MeasurableCriterion(criterion_id="B", statement="2 of 9 sign", required_successes=2, population=9, hard_gate=True),
        ]
        ledger = _derive(_state(measurable_criteria=criteria))
        self.assertEqual(ledger["predictions"][0]["criterion_id"], "B")

    def test_no_prediction_tied_to_the_primary_decision_is_a_warning_not_a_block(self):
        state = _state(measurable_criteria=[], success_metrics=[])
        ledger = pl.apply_prediction_ledger(state, today=TODAY)
        self.assertEqual([p["source"] for p in ledger["predictions"]], [pl.SOURCE_HYPOTHESIS])
        self.assertEqual(ledger["warnings"], [pl.WARNING_NO_PRIMARY])
        readiness = build_delivery_review_readiness(state.project_id, state)
        self.assertIn(pl.WARNING_MESSAGES[pl.WARNING_NO_PRIMARY], readiness.review_warnings)
        self.assertFalse(any("prediction" in reason.lower() for reason in readiness.blocking_reasons))

    def test_no_valid_prediction_warns_the_operator_without_blocking(self):
        state = _state(review_date="2026-01-01")
        ledger = pl.apply_prediction_ledger(state, today=TODAY)
        self.assertEqual(ledger["predictions"], [])
        self.assertEqual(ledger["warnings"], [pl.WARNING_NO_VALID])
        readiness = build_delivery_review_readiness(state.project_id, state)
        self.assertIn(pl.WARNING_MESSAGES[pl.WARNING_NO_VALID], readiness.review_warnings)
        self.assertEqual(readiness.source_signals["prediction_ledger"]["prediction_count"], 0)
        self.assertFalse(any("prediction" in reason.lower() for reason in readiness.blocking_reasons))

    def test_a_project_never_finalized_has_no_ledger_warning(self):
        readiness = build_delivery_review_readiness("fresh", ProjectState(project_id="fresh"))
        self.assertFalse(any("prediction" in w.lower() for w in readiness.review_warnings))


class _LedgerStoreTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pl._reset_memory_for_tests()
        decision_events._reset_memory_for_tests()
        self._pool_patch = patch("store._get_pool", new=AsyncMock(return_value=None))
        self._pool_patch.start()
        self._events_patch = patch("decision_events._get_pool", new=AsyncMock(return_value=None))
        self._events_patch.start()

    async def asyncTearDown(self):
        self._pool_patch.stop()
        self._events_patch.stop()
        pl._reset_memory_for_tests()
        decision_events._reset_memory_for_tests()

    async def _finalize(self, state: ProjectState, today: date = TODAY) -> dict:
        pl.apply_prediction_ledger(
            state, today=today, now=datetime(today.year, today.month, today.day, 12, tzinfo=timezone.utc)
        )
        await pl.sync_predictions(state)
        return state.prediction_ledger

    def _events(self, state: ProjectState, event_type: str) -> list[dict]:
        return [e for e in decision_events._mem_events.get(state.project_id, []) if e["event_type"] == event_type]

    async def _rows(self, state: ProjectState, status: str = "all") -> list[dict]:
        return await pl.list_predictions(state.project_id, status=status, today=TODAY)


class TestPersistenceLifecycle(_LedgerStoreTestCase):
    async def test_recovered_worker_cannot_withdraw_or_replace_predictions(self):
        from runtime import run_state

        state = _state()
        await self._finalize(state)
        before = await self._rows(state, "pending")
        self.assertTrue(before)
        run = (await run_state.create_workflow_run(state.project_id)).run
        async with run_state.workflow_owner(run.run_id, state.project_id):
            await run_state.mark_run_failed(run.run_id, error="recovered")
            state.prediction_ledger = {"predictions": []}
            sync = await pl.sync_predictions(state)
            withdrawal = await pl.withdraw_predictions(state, reason="strategy_rerun")
            for result in (sync, withdrawal):
                self.assertEqual(result["error_type"], "WorkflowRunStateError")
            self.assertEqual(await self._rows(state, "pending"), before)
        # A direct operator action outside the worker is still permitted.
        result = await pl.withdraw_predictions(state, reason="operator_edit")
        self.assertEqual(result["status"], "withdrawn")
        self.assertEqual(await self._rows(state, "pending"), [])

    async def test_finalization_persists_pending_outcomes_with_events_and_provenance(self):
        state = _state()
        state.build_provenance = {
            "code_version": "4.4.0", "git_sha": "a" * 40, "git_sha_status": "exact",
            "git_sha_source": "env:V4_GIT_SHA", "recorded_at": "2026-12-01T09:00:00+00:00",
        }
        ledger = await self._finalize(state)

        rows = await self._rows(state)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["status"] == pl.STATUS_PENDING and row["realized"] is None for row in rows))
        self.assertEqual({row["git_sha"] for row in rows}, {"a" * 40})
        self.assertEqual({row["phase"] for row in rows}, {pl.PHASE_HYPOTHESIS, pl.PHASE_STRATEGY_CONFIDENCE})
        self.assertEqual(ledger["persistence"]["created"], 3)
        created = self._events(state, "prediction.created")
        self.assertEqual(len(created), 3)
        self.assertEqual({e["payload"]["prediction_key"] for e in created}, {r["prediction_key"] for r in rows})

    async def test_finalizing_again_on_another_day_neither_duplicates_nor_moves_due_dates(self):
        state = _state()
        await self._finalize(state, today=TODAY)
        first = {row["prediction_key"]: row["due_date"] for row in await self._rows(state)}

        state.phase_run_completed_at["report"] = "2026-12-20T08:00:00"
        ledger = await self._finalize(state, today=date(2026, 12, 20))

        second = {row["prediction_key"]: row["due_date"] for row in await self._rows(state)}
        self.assertEqual(second, first)
        self.assertEqual(ledger["persistence"]["created"], 0)
        self.assertEqual(len(self._events(state, "prediction.created")), 3)
        self.assertEqual({p["due_date"] for p in ledger["predictions"]}, set(first.values()))

    async def test_due_date_is_not_part_of_the_key(self):
        a = _derive(_state(review_date="Day 90"))
        b = _derive(_state(review_date="2027-06-01"))
        self.assertEqual([p["prediction_key"] for p in a["predictions"]], [p["prediction_key"] for p in b["predictions"]])

    async def test_a_dropped_pending_prediction_is_superseded_and_returns_when_derived_again(self):
        state = _state()
        await self._finalize(state)
        old_c1 = (await self._rows(state))[0]["prediction_key"]

        state.strategy.measurable_criteria[0].required_successes = 4
        ledger = await self._finalize(state)
        statuses = {row["prediction_key"]: row["status"] for row in await self._rows(state, "all")}
        self.assertEqual(statuses[old_c1], pl.STATUS_SUPERSEDED)
        self.assertEqual(ledger["persistence"], {"status": "persisted", "backend": "memory", "created": 1,
                                                 "reinstated": 0, "updated": 0, "superseded": 1,
                                                 "skipped_manually_resolved": []})
        self.assertEqual([e["payload"]["prediction_key"] for e in self._events(state, "prediction.superseded")], [old_c1])

        state.strategy.measurable_criteria[0].required_successes = 3
        await self._finalize(state)
        statuses = {row["prediction_key"]: row["status"] for row in await self._rows(state, "all")}
        self.assertEqual(statuses[old_c1], pl.STATUS_PENDING)
        self.assertEqual(len(self._events(state, "prediction.reinstated")), 1)

    async def test_resolved_and_expired_rows_are_never_superseded(self):
        state = _state()
        await self._finalize(state)
        rows = await self._rows(state)
        resolved = await pl.resolve_prediction(state.project_id, rows[0]["id"], realized=True, recorded_by="op")
        await pl.expire_overdue_predictions(today=date(2027, 12, 1))
        expired_keys = {r["prediction_key"] for r in await self._rows(state, "expired")}
        self.assertEqual(len(expired_keys), 2)

        # A new strategy that derives none of the earlier keys.
        state.strategy = state.strategy.model_copy(
            update={"measurable_criteria": [], "preliminary_verdicts": [], "success_metrics": []}
        )
        await self._finalize(state)
        statuses = {row["prediction_key"]: row["status"] for row in await self._rows(state, "all")}
        self.assertEqual(statuses[resolved["prediction_key"]], pl.STATUS_RESOLVED)
        self.assertTrue(all(statuses[key] == pl.STATUS_EXPIRED for key in expired_keys))
        self.assertEqual(self._events(state, "prediction.superseded"), [])

    async def test_time_passing_alone_does_not_supersede(self):
        state = _state()
        await self._finalize(state)
        # Re-finalized after every due date: nothing is valid any more, yet the
        # same expectations stand and stay pending.
        ledger = await self._finalize(state, today=date(2027, 6, 1))
        self.assertEqual(ledger["predictions"], [])
        self.assertEqual(len(ledger["retained_keys"]), 3)
        self.assertTrue(all(row["status"] == pl.STATUS_PENDING for row in await self._rows(state, "all")))

    async def test_resolving_twice_is_rejected(self):
        state = _state()
        await self._finalize(state)
        prediction_id = (await self._rows(state))[0]["id"]

        row = await pl.resolve_prediction(state.project_id, prediction_id, realized=False, recorded_by="op")
        self.assertEqual((row["status"], row["realized"]), (pl.STATUS_RESOLVED, False))
        with self.assertRaises(pl.PredictionNotResolvable) as raised:
            await pl.resolve_prediction(state.project_id, prediction_id, realized=True, recorded_by="op")
        self.assertEqual(raised.exception.status, pl.STATUS_RESOLVED)
        self.assertEqual(len(self._events(state, "prediction.resolved")), 1)
        with self.assertRaises(pl.PredictionNotFound):
            await pl.resolve_prediction("other-project", prediction_id, realized=True)

    async def test_resolving_twice_is_rejected_for_an_expired_prediction_too(self):
        state = _state()
        await self._finalize(state)
        prediction_id = (await self._rows(state))[0]["id"]
        await pl.expire_overdue_predictions(today=date(2027, 12, 1))

        await pl.resolve_prediction(state.project_id, prediction_id, realized=True)
        with self.assertRaises(pl.PredictionNotResolvable) as raised:
            await pl.resolve_prediction(state.project_id, prediction_id, realized=False)
        self.assertEqual(raised.exception.status, pl.STATUS_RESOLVED)

    async def test_a_superseded_prediction_cannot_be_resolved(self):
        state = _state()
        await self._finalize(state)
        prediction_id = (await self._rows(state))[0]["id"]
        await pl.withdraw_predictions(state, reason="strategy_rerun")
        with self.assertRaises(pl.PredictionNotResolvable) as raised:
            await pl.resolve_prediction(state.project_id, prediction_id, realized=True)
        self.assertEqual(raised.exception.status, pl.STATUS_SUPERSEDED)

    async def test_an_overdue_prediction_expires_and_can_still_be_resolved(self):
        state = _state()
        await self._finalize(state)
        rows = await self._rows(state)
        due = min(date.fromisoformat(row["due_date"]) for row in rows)

        self.assertEqual(await pl.expire_overdue_predictions(today=due), [])  # due today: still pending
        overdue = await pl.list_predictions(state.project_id, status="overdue", today=date(2027, 12, 1))
        self.assertEqual(len(overdue), 3)

        expired = await pl.expire_overdue_predictions(today=date(2027, 12, 1))
        self.assertEqual(len(expired), 3)
        self.assertTrue(all(row["status"] == pl.STATUS_EXPIRED for row in await self._rows(state, "all")))
        self.assertEqual(len(self._events(state, "prediction.expired")), 3)

        row = await pl.resolve_prediction(state.project_id, rows[0]["id"], realized=True, recorded_by="op")
        self.assertEqual((row["status"], row["realized"]), (pl.STATUS_RESOLVED, True))
        self.assertIsNotNone(row["resolution_date"])
        self.assertIsNotNone(row["expired_at"])  # the history is kept
        self.assertEqual(len(await self._rows(state, "expired")), 2)

    async def test_persistence_failure_is_recorded_and_never_raised(self):
        class _BrokenPool:
            def acquire(self):
                raise ConnectionError("db down")

        state = _state()
        pl.apply_prediction_ledger(state, today=TODAY)
        result = await pl.sync_predictions(state, pool=_BrokenPool())
        self.assertEqual(result, {"status": "failed", "error_type": "ConnectionError"})
        self.assertEqual(state.prediction_ledger["persistence"]["status"], "failed")


class TestReviewFindings(_LedgerStoreTestCase):
    """Regressions for the /code-review findings on this branch."""

    async def test_reordering_criteria_keeps_their_keys(self):
        state = _state()
        await self._finalize(state)
        resolved_id = next(r["id"] for r in await self._rows(state) if r["criterion_id"] == "C1")
        await pl.resolve_prediction(state.project_id, resolved_id, realized=True)

        criteria = list(state.strategy.measurable_criteria)
        new = MeasurableCriterion(criterion_id="C0", statement="1 of 5 accounts renew", required_successes=1, population=5)
        state.strategy.measurable_criteria = [new, criteria[1], criteria[0]]
        ledger = await self._finalize(state)

        self.assertEqual(ledger["persistence"]["created"], 1)  # C0 only
        self.assertEqual(ledger["persistence"]["superseded"], 0)
        c1_rows = [r for r in await self._rows(state) if r["criterion_id"] == "C1"]
        self.assertEqual([r["status"] for r in c1_rows], [pl.STATUS_RESOLVED])

    async def test_a_changed_review_date_refreshes_the_pending_row_once(self):
        state = _state()
        await self._finalize(state)
        state.strategy.review_date = "2027-06-01"
        ledger = await self._finalize(state)
        self.assertEqual(ledger["persistence"]["updated"], 3)
        self.assertEqual({r["due_date"] for r in await self._rows(state)}, {"2027-06-01"})
        self.assertEqual(len(self._events(state, "prediction.updated")), 3)

        again = await self._finalize(state)
        self.assertEqual((again["persistence"]["created"], again["persistence"]["updated"]), (0, 0))

    async def test_the_updated_event_carries_previous_and_new_probability_and_due_date(self):
        state = _state()
        await self._finalize(state)
        state.strategy.review_date = "2027-06-01"
        state.strategy.confidence = "High"
        await self._finalize(state)

        events = {e["payload"]["criterion_id"]: e["payload"] for e in self._events(state, "prediction.updated")}
        c1 = events["C1"]  # probability from the confidence label: 0.60 -> 0.75
        self.assertEqual(c1["previous"], {"predicted_probability": 0.60, "due_date": "2027-03-01"})
        self.assertEqual(c1["new"], {"predicted_probability": 0.75, "due_date": "2027-06-01"})
        c2 = events["C2"]  # probability from H1's posterior: unchanged
        self.assertEqual(c2["previous"], {"predicted_probability": 0.6, "due_date": "2027-03-01"})
        self.assertEqual(c2["new"], {"predicted_probability": 0.6, "due_date": "2027-06-01"})

    async def test_a_resolved_row_is_not_refreshed(self):
        state = _state()
        await self._finalize(state)
        row = (await self._rows(state))[0]
        await pl.resolve_prediction(state.project_id, row["id"], realized=True)
        state.strategy.review_date = "2027-06-01"
        await self._finalize(state)
        resolved = next(r for r in await self._rows(state, "resolved") if r["id"] == row["id"])
        self.assertEqual(resolved["due_date"], row["due_date"])

    async def test_withdrawing_supersedes_pending_and_clears_the_ledger(self):
        state = _state()
        await self._finalize(state)
        row = (await self._rows(state))[0]
        await pl.resolve_prediction(state.project_id, row["id"], realized=True)

        result = await pl.withdraw_predictions(state, reason="strategy_rerun")
        self.assertEqual(result, {"status": "withdrawn", "superseded": 2})
        self.assertEqual(state.prediction_ledger, {})
        self.assertEqual(await self._rows(state, "pending"), [])
        self.assertEqual(len(await self._rows(state, "resolved")), 1)
        reasons = {e["payload"]["reason"] for e in self._events(state, "prediction.superseded")}
        self.assertEqual(reasons, {"strategy_rerun"})
        self.assertFalse(any(
            "prediction" in w.lower() for w in build_delivery_review_readiness(state.project_id, state).review_warnings
        ))

    async def test_an_operator_strategy_edit_withdraws_the_predictions(self):
        import api
        import store

        state = _state()
        await self._finalize(state)
        await store.save(state)
        payload = state.strategy.model_dump(mode="json")
        payload["executive_strategy"] = "Run a smaller pilot."
        with patch("api.workflow_run_state.has_active_project_run", new=AsyncMock(return_value=False)):
            await api.patch_phase_output(state.project_id, "strategy", payload)
        self.assertEqual(await self._rows(state, "pending"), [])
        self.assertEqual((await store.load(state.project_id)).prediction_ledger, {})

    async def test_an_accepted_operator_strategy_edit_records_a_new_anchor(self):
        """Codex P2: an edited strategy must still anchor relative review dates."""
        import api
        import store

        state = _state()
        await self._finalize(state)
        await store.save(state)
        payload = state.strategy.model_dump(mode="json")
        payload["executive_strategy"] = "Run a smaller pilot."
        with patch("api.workflow_run_state.has_active_project_run", new=AsyncMock(return_value=False)):
            await api.patch_phase_output(state.project_id, "strategy", payload)

        edited = await store.load(state.project_id)
        # An edit is not a model run: the completion timestamp stays unset
        # (test_operator_dossier pins this), and the edit itself anchors.
        self.assertNotIn("strategy", edited.phase_run_completed_at)
        anchor = pl.strategy_anchor(edited)
        self.assertIsNotNone(anchor)
        ledger = _derive(edited, today=anchor.date())
        self.assertNotIn(pl.REASON_NO_ANCHOR, _reasons(ledger, "strategy.measurable_criteria[id=C1]"))
        self.assertTrue(any(p["source_ref"] == "strategy.measurable_criteria[id=C1]" for p in ledger["predictions"]))

    def test_a_model_run_anchor_wins_over_an_earlier_operator_edit(self):
        state = _state()
        state.policy_audit_log.append(
            {"ts": datetime(2026, 11, 1).timestamp(), "event_type": "operator_state_edit",
             "phase": "strategy", "details": {"section": "strategy"}}
        )
        self.assertEqual(pl.strategy_anchor(state), datetime.fromisoformat(STRATEGY_DONE))

    def test_no_anchor_without_a_run_or_a_strategy_edit(self):
        state = _state()
        state.phase_run_completed_at.pop("strategy")
        state.policy_audit_log.append(
            {"ts": datetime(2026, 11, 1).timestamp(), "event_type": "operator_state_edit",
             "phase": "monitor", "details": {"section": "monitor"}}
        )
        self.assertIsNone(pl.strategy_anchor(state))

    async def test_a_manual_upstream_rerun_withdraws_the_invalidated_strategys_predictions(self):
        """Codex P2: POST /phase on an upstream phase clears Strategy, so its predictions go too."""
        import api
        import store

        state = _state()
        await self._finalize(state)
        await store.save(state)
        with patch("api.workflow_run_state.has_active_project_run", new=AsyncMock(return_value=False)), \
                patch("api.run_phase_node", new=AsyncMock(side_effect=lambda s, phase: s)):
            await api.run_single_phase_endpoint(state.project_id, api.RunPhaseRequest(phase="hypotheses"))

        self.assertEqual(await self._rows(state, "pending"), [])
        superseded = self._events(state, "prediction.superseded")
        self.assertEqual(len(superseded), 3)
        self.assertEqual({e["payload"]["reason"] for e in superseded}, {"upstream_rerun:hypotheses"})
        self.assertEqual((await store.load(state.project_id)).prediction_ledger, {})

    async def test_a_manual_report_rerun_keeps_the_predictions(self):
        import api
        import store

        state = _state()
        await self._finalize(state)
        await store.save(state)
        with patch("api.workflow_run_state.has_active_project_run", new=AsyncMock(return_value=False)), \
                patch("api.run_phase_node", new=AsyncMock(side_effect=lambda s, phase: s)):
            await api.run_single_phase_endpoint(state.project_id, api.RunPhaseRequest(phase="report"))
        self.assertEqual(len(await self._rows(state, "pending")), 3)

    async def test_a_workflow_resume_that_invalidates_strategy_withdraws_its_predictions(self):
        """The resumable runner clears Strategy too; a run that halts before it must not leave them pending."""
        import orchestrator
        from state import PhaseStatus

        state = _state()
        await self._finalize(state)
        for phase in ("classify", "strategy", "report"):
            state.phase_status[phase] = PhaseStatus.COMPLETED
        state.phase_status["hypotheses"] = PhaseStatus.STALE

        async def _halt(s, phase):
            s.phase_status[phase] = PhaseStatus.FAILED
            return s

        with patch("orchestrator.get_first_unfinished_phase", return_value="hypotheses"), \
                patch("orchestrator.run_phase_node", new=AsyncMock(side_effect=_halt)):
            await orchestrator.run_workflow_sequence(state)

        self.assertEqual(await self._rows(state, "pending"), [])
        self.assertEqual(
            {e["payload"]["reason"] for e in self._events(state, "prediction.superseded")},
            {"workflow_resume:hypotheses"},
        )

    async def test_manual_outcome_on_an_unmigrated_schema_is_a_clear_503(self):
        import api
        from fastapi import HTTPException

        class UndefinedColumnError(Exception):
            pass

        class _Conn:
            async def fetchval(self, *args):
                raise UndefinedColumnError('column "prediction_key" does not exist')

        class _Pool:
            def acquire(self):
                conn = _Conn()

                class _Ctx:
                    async def __aenter__(self):
                        return conn

                    async def __aexit__(self, *exc):
                        return False

                return _Ctx()

        with patch("store._get_pool", new=AsyncMock(return_value=_Pool())):
            with self.assertRaises(HTTPException) as raised:
                await api.record_outcome(
                    "p", api.OutcomeRecord(hypothesis_id="H1", phase="strategy", predicted_probability=0.5, realized=True)
                )
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("v65", raised.exception.detail)


class TestOutcomesEndpoint(_LedgerStoreTestCase):
    async def test_resolve_through_the_outcomes_endpoint_and_reject_a_second_time(self):
        import api
        from fastapi import HTTPException

        state = _state()
        await self._finalize(state)
        prediction_id = (await self._rows(state))[0]["id"]

        response = await api.record_outcome(
            state.project_id, api.OutcomeRecord(prediction_id=prediction_id, realized=True, recorded_by="op")
        )
        self.assertEqual(response["status"], "resolved")
        self.assertEqual(response["prediction"]["status"], pl.STATUS_RESOLVED)

        with self.assertRaises(HTTPException) as raised:
            await api.record_outcome(
                state.project_id, api.OutcomeRecord(prediction_id=prediction_id, realized=False, recorded_by="op")
            )
        self.assertEqual(raised.exception.status_code, 409)

        with self.assertRaises(HTTPException) as missing:
            await api.record_outcome(state.project_id, api.OutcomeRecord(prediction_id="nope", realized=True))
        self.assertEqual(missing.exception.status_code, 404)

    async def test_pending_and_overdue_listing(self):
        import api

        state = _state()
        await self._finalize(state)
        pending = await api.project_predictions(state.project_id, status="pending")
        self.assertEqual(len(pending["predictions"]), 3)
        self.assertFalse(any(row["overdue"] for row in pending["predictions"]))
        everything = await api.predictions_for_review(status="all")
        self.assertEqual(len(everything["predictions"]), 3)

    def test_a_manual_outcome_still_needs_hypothesis_phase_and_probability(self):
        import api
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            api.OutcomeRecord(realized=True)
        api.OutcomeRecord(hypothesis_id="H1", phase="classify", predicted_probability=0.5, realized=True)


class TestThresholdUnits(_LedgerStoreTestCase):
    """Codex P2: "> 40%" must not become "> 40", in storage, display or identity."""

    H2 = "strategy.preliminary_verdicts[id=H2]"

    def test_a_percentage_confirm_keeps_its_unit(self):
        ledger = _derive(_state())
        h2 = _by_ref(ledger, self.H2)
        self.assertEqual((h2["comparator"], h2["threshold_value"], h2["threshold_unit"]), (">", 40.0, "%"))
        self.assertEqual(_by_ref(ledger, "strategy.measurable_criteria[id=C1]")["threshold_unit"], "")

    def test_percentage_and_count_thresholds_get_different_keys(self):
        percent = _derive(_state())
        count_state = _state()
        count_state.hypotheses[1].confirm = ">40"
        count = _derive(count_state)
        self.assertEqual(_by_ref(count, self.H2)["threshold_unit"], "")
        self.assertNotEqual(_by_ref(percent, self.H2)["prediction_key"], _by_ref(count, self.H2)["prediction_key"])

    def test_a_unitless_threshold_keeps_its_key(self):
        args = ("p", pl.SOURCE_MEASURABLE_CRITERION, "r", "m", ">=", 3)
        self.assertEqual(pl.prediction_key(*args), pl.prediction_key(*args, ""))
        self.assertNotEqual(pl.prediction_key(*args), pl.prediction_key(*args, "%"))

    async def test_the_unit_is_stored_and_carried_by_the_created_event(self):
        state = _state()
        await self._finalize(state)
        row = next(r for r in await self._rows(state) if r["source_ref"] == self.H2)
        self.assertEqual(row["threshold_unit"], "%")
        event = next(e for e in self._events(state, "prediction.created")
                     if e["payload"]["source_ref"] == self.H2)
        self.assertEqual(event["payload"]["threshold_unit"], "%")

    def test_the_dashboard_shows_the_unit(self):
        html = (Path(__file__).resolve().parents[2] / "dashboards" / "index.html").read_text(encoding="utf-8")
        self.assertIn("String(r.threshold_value) + (r.threshold_unit || '')", html)


class TestWithdrawalRetry(_LedgerStoreTestCase):
    """Codex P2: a failed withdrawal must not lose its retry trigger."""

    async def _fail_withdrawal(self, state: ProjectState, reason: str = "operator_edit:strategy") -> dict:
        with patch.object(pl, "_pool", new=AsyncMock(side_effect=ConnectionError("db down"))):
            return await pl.withdraw_predictions(state, reason=reason)

    async def test_a_failed_withdrawal_keeps_a_marker_and_the_next_one_supersedes(self):
        state = _state()
        await self._finalize(state)
        pending = len(await self._rows(state, "pending"))
        self.assertGreater(pending, 0)

        failed = await self._fail_withdrawal(state)
        self.assertEqual(failed, {"status": "failed", "error_type": "ConnectionError"})
        marker = state.prediction_ledger[pl.PENDING_WITHDRAWAL]
        self.assertEqual(marker["reason"], "operator_edit:strategy")
        self.assertNotIn("predictions", state.prediction_ledger)
        self.assertEqual(len(await self._rows(state, "pending")), pending)

        retried = await pl.withdraw_if_strategy_invalidated(state, ["strategy"], reason="upstream_rerun:plan")
        self.assertEqual(retried, {"status": "withdrawn", "superseded": pending})
        self.assertEqual(state.prediction_ledger, {})
        self.assertEqual(await self._rows(state, "pending"), [])
        reasons = {e["payload"]["reason"] for e in self._events(state, "prediction.superseded")}
        self.assertEqual(reasons, {"upstream_rerun:plan"})

    async def test_the_marker_survives_a_save_and_warns_before_delivery(self):
        import store

        state = _state()
        await self._finalize(state)
        await self._fail_withdrawal(state)
        await store.save(state)
        loaded = await store.load(state.project_id)
        self.assertIn(pl.PENDING_WITHDRAWAL, loaded.prediction_ledger)

        readiness = build_delivery_review_readiness(loaded.project_id, loaded)
        self.assertIn(pl.WARNING_MESSAGES[pl.WARNING_WITHDRAWAL_PENDING], readiness.review_warnings)
        self.assertFalse(any("prediction" in reason.lower() for reason in readiness.blocking_reasons))

        self.assertEqual((await pl.withdraw_predictions(loaded, reason="workflow_resume:plan"))["status"], "withdrawn")
        self.assertEqual(await self._rows(loaded, "pending"), [])

    async def test_a_report_finalization_after_a_failed_withdrawal_supersedes_stale_keys(self):
        state = _state()
        await self._finalize(state)
        stale = {r["prediction_key"] for r in await self._rows(state, "pending")}
        await self._fail_withdrawal(state)

        state.strategy.measurable_criteria = []
        state.strategy.success_metrics = []
        ledger = await self._finalize(state)
        self.assertNotIn(pl.PENDING_WITHDRAWAL, ledger)
        derived = {item["prediction_key"] for item in ledger["predictions"]}
        self.assertTrue(stale - derived)
        still_pending = {r["prediction_key"] for r in await self._rows(state, "pending")}
        self.assertEqual(still_pending, derived)


class TestPromptIsolation(unittest.TestCase):
    """The ledger is an operator record: no prompt builder may read it (cf. #135)."""

    def test_no_prompt_contains_the_ledger(self):
        import orchestrator
        from state import REPORT_MODE_DECISION_MEMO_PILOT_PLAN
        from tests.test_workflow_runner import make_completed_state

        marker = "LEDGER_MARKER_7f3a9c"
        state = make_completed_state("prompt-isolation")
        pl.apply_prediction_ledger(state, today=TODAY)
        state.prediction_ledger = {
            "marker": marker,
            "predictions": [{"metric": marker, "prediction_key": marker, "owner": marker}],
            "rejected": [{"metric": marker, "reasons": [marker]}],
            "warnings": [marker],
        }

        prompts = {phase: builder(state) for phase, builder in orchestrator.PROMPT_BUILDERS.items()}
        prompts["system"] = "".join(orchestrator.build_system_prompt(phase) for phase in orchestrator.PROMPT_BUILDERS)
        prompts["strategy_recovery"] = orchestrator.build_strategy_recovery_prompt(
            state, stop_reason="max_tokens", initial_response="{}"
        )
        memo = state.model_copy(update={"report_mode": REPORT_MODE_DECISION_MEMO_PILOT_PLAN})
        prompts["report_decision_memo"] = orchestrator.build_report_prompt(memo)

        self.assertEqual(len(prompts), len(orchestrator.PROMPT_BUILDERS) + 3)
        for name, prompt in prompts.items():
            self.assertTrue(prompt, name)
            self.assertNotIn(marker, prompt, name)



# ══════════════════════════════════════════════════════════════════════════
# Structured criterion fields: comparator, threshold_value, threshold_unit, due
# ══════════════════════════════════════════════════════════════════════════

C1_REF = "strategy.measurable_criteria[id=C1]"
C3_REF = "strategy.measurable_criteria[id=C3]"
C4_REF = "strategy.measurable_criteria[id=C4]"
H2_REF = "strategy.preliminary_verdicts[id=H2]"
# The first pilot run's review_date, verbatim: two milestones in one field.
TWO_DATE_REVIEW = "End of Week 2 (after benchmark suite completes); then end of Week 4 (after Sonnet canary Gate A)"


def _with_criteria(*extra: MeasurableCriterion, **strategy_overrides) -> ProjectState:
    state = _state(**strategy_overrides)
    state.strategy.measurable_criteria = list(state.strategy.measurable_criteria) + list(extra)
    return state


def _cost_criterion(**fields) -> MeasurableCriterion:
    values = {"criterion_id": "C3", "statement": "Mean run cost stays under the ceiling",
              "comparator": "<", "threshold_value": 4.31}
    values.update(fields)
    return MeasurableCriterion(**values)


class TestStructuredCriterionThreshold(unittest.TestCase):
    def test_a_stated_threshold_is_read_when_there_is_no_count(self):
        ledger = _derive(_with_criteria(_cost_criterion()))
        c3 = next(p for p in ledger["predictions"] if p["source_ref"] == C3_REF)
        self.assertEqual((c3["comparator"], c3["threshold_value"], c3["threshold_unit"]), ("<", 4.31, ""))
        self.assertTrue(c3["primary_decision"])
        self.assertEqual(c3["metric"], "Mean run cost stays under the ceiling")

    def test_a_percentage_threshold_keeps_its_unit_and_its_own_key(self):
        percent = _by_ref(_derive(_with_criteria(_cost_criterion(comparator="<=", threshold_value=1, threshold_unit="%"))), C3_REF)
        bare = _by_ref(_derive(_with_criteria(_cost_criterion(comparator="<=", threshold_value=1))), C3_REF)
        self.assertEqual((percent["comparator"], percent["threshold_value"], percent["threshold_unit"]), ("<=", 1.0, "%"))
        self.assertNotIn("reasons", percent)
        self.assertNotEqual(percent["prediction_key"], bare["prediction_key"])

    def test_required_successes_wins_and_keeps_the_count_key(self):
        before = _by_ref(_derive(_state()), C1_REF)
        state = _state()
        state.strategy.measurable_criteria[0].comparator = "<"
        state.strategy.measurable_criteria[0].threshold_value = 99
        state.strategy.measurable_criteria[0].threshold_unit = "%"
        after = _by_ref(_derive(state), C1_REF)
        self.assertEqual((after["comparator"], after["threshold_value"], after["threshold_unit"]), (">=", 3.0, ""))
        self.assertEqual(after["prediction_key"], before["prediction_key"])

    # Until pilot run 2 another unit was rejected outright. The model wrote
    # "USD" for two cost criteria (C4 <= 5, C5 <= 27) although the prompt asks
    # for an empty unit, and a verifiable hard gate was lost. The outcomes
    # table still stores only "" and "%", so the unit now moves to the metric
    # text; the value is never changed and a percentage is never converted.
    def _unit_case(self, unit: str, statement: str = "Mean run cost stays under the ceiling") -> dict:
        return _by_ref(_derive(_with_criteria(_cost_criterion(statement=statement, threshold_unit=unit))), C3_REF)

    def test_a_unit_the_outcomes_table_cannot_store_moves_to_the_metric_text(self):
        c3 = self._unit_case("USD")
        self.assertNotIn("reasons", c3)
        self.assertEqual((c3["comparator"], c3["threshold_value"], c3["threshold_unit"]), ("<", 4.31, ""))
        self.assertEqual(c3["metric"], "Mean run cost stays under the ceiling (unit: USD)")
        self.assertEqual(c3["diagnostics"], [f"{pl.DIAGNOSTIC_UNIT_MOVED_TO_METRIC}: USD"])

    def test_a_unit_the_metric_already_names_is_not_repeated(self):
        dollars = self._unit_case("$", "Nightly Batch API cost per run ≤ $5")
        self.assertEqual(dollars["metric"], "Nightly Batch API cost per run ≤ $5")
        self.assertEqual((dollars["threshold_value"], dollars["threshold_unit"]), (4.31, ""))
        self.assertEqual(dollars["diagnostics"], [f"{pl.DIAGNOSTIC_UNIT_MOVED_TO_METRIC}: $"])
        for statement in ("p95 latency stays under 300 ms", "p95 latency stays under 300ms"):
            millis = self._unit_case("ms", statement)
            self.assertEqual(millis["metric"], statement)
            self.assertEqual((millis["threshold_value"], millis["threshold_unit"]), (4.31, ""))
            self.assertEqual(millis["diagnostics"], [f"{pl.DIAGNOSTIC_UNIT_MOVED_TO_METRIC}: ms"])

    def test_a_criterion_without_a_statement_is_still_rejected_for_its_missing_metric(self):
        bare = self._unit_case("USD", "")
        self.assertIn(pl.REASON_MISSING_METRIC, bare["reasons"])
        self.assertEqual(bare["metric"], "")

    def test_a_unit_inside_another_word_is_not_taken_as_named(self):
        millis = self._unit_case("ms", "Failed items stay under the ceiling")
        self.assertEqual(millis["metric"], "Failed items stay under the ceiling (unit: ms)")

    def test_a_percentage_is_never_normalized(self):
        percent = self._unit_case("%")
        self.assertNotIn("reasons", percent)
        self.assertEqual((percent["threshold_value"], percent["threshold_unit"]), (4.31, "%"))
        self.assertEqual(percent["metric"], "Mean run cost stays under the ceiling")
        self.assertEqual(percent["diagnostics"], [])
        for unit in ("percent", "pct", "pp", "percentage points", "bps", "puntos porcentuales"):
            c3 = self._unit_case(unit)
            self.assertIn(pl.REASON_UNSUPPORTED_THRESHOLD_UNIT, c3["reasons"], unit)
            self.assertEqual((c3["threshold_value"], c3["threshold_unit"]), (4.31, unit), unit)
            self.assertEqual(c3["metric"], "Mean run cost stays under the ceiling", unit)

    def test_a_moved_unit_gets_its_own_key(self):
        bare = self._unit_case("")
        dollars = self._unit_case("USD")
        self.assertNotEqual(bare["prediction_key"], dollars["prediction_key"])

    def test_a_moved_unit_keeps_the_owner_of_the_metric_as_written(self):
        # _state()'s monitor schedules "Weekly active editors" with an owner.
        c3 = self._unit_case("USD", "Weekly active editors")
        self.assertEqual(c3["metric"], "Weekly active editors (unit: USD)")
        self.assertEqual(c3["owner"], "Head of editorial")

    def test_no_diagnostic_without_a_moved_unit(self):
        self.assertEqual(_by_ref(_derive(_state()), C1_REF)["diagnostics"], [])

    def test_a_half_stated_threshold_is_rejected(self):
        no_value = _by_ref(_derive(_with_criteria(_cost_criterion(threshold_value=None))), C3_REF)
        self.assertIn(pl.REASON_MISSING_THRESHOLD, no_value["reasons"])
        no_comparator = _by_ref(_derive(_with_criteria(_cost_criterion(comparator=None))), C3_REF)
        self.assertIn(pl.REASON_MISSING_COMPARATOR, no_comparator["reasons"])

    def test_threshold_text_in_the_statement_alone_is_never_read(self):
        for statement in (
            "Run cost < 4.31 after migration",
            "Parse-failure rate ≤ 4.x baseline + 1 percentage point",
            "Score ≥ current baseline",
            "Token ratio between 0.85 and 1.15",
        ):
            c3 = _by_ref(_derive(_with_criteria(MeasurableCriterion(criterion_id="C3", statement=statement))), C3_REF)
            self.assertIn(pl.REASON_MISSING_THRESHOLD, c3["reasons"], statement)
            self.assertIsNone(c3["threshold_value"], statement)


class TestStructuredCriterionDueDate(unittest.TestCase):
    def test_the_criterions_own_iso_date_wins_over_review_date(self):
        c3 = _by_ref(_derive(_with_criteria(_cost_criterion(due="2027-02-01"))), C3_REF)
        self.assertEqual(c3["due_date"], "2027-02-01")
        self.assertEqual(c3["due_date_basis"], f"{C3_REF}.due: 2027-02-01")
        # The others still take review_date ("Day 90" from 2026-12-01).
        self.assertEqual(_by_ref(_derive(_with_criteria(_cost_criterion(due="2027-02-01"))), C1_REF)["due_date"], "2027-03-01")

    def test_an_own_relative_horizon_is_anchored_to_the_strategy_run(self):
        c3 = _by_ref(_derive(_with_criteria(_cost_criterion(due="6 weeks"))), C3_REF)
        self.assertEqual(c3["due_date"], "2027-01-12")

    def test_criteria_resolving_at_different_times_get_different_dates(self):
        state = _with_criteria(
            _cost_criterion(due="2 weeks"),
            _cost_criterion(criterion_id="C4", statement="Quality score holds", comparator=">=", threshold_value=80,
                            due="4 weeks"),
        )
        ledger = _derive(state)
        self.assertEqual(_by_ref(ledger, C3_REF)["due_date"], "2026-12-15")
        self.assertEqual(_by_ref(ledger, C4_REF)["due_date"], "2026-12-29")

    def test_an_unreadable_own_due_date_rejects_without_falling_back_to_review_date(self):
        c3 = _by_ref(_derive(_with_criteria(_cost_criterion(due="End of Week 2"))), C3_REF)
        self.assertIsNone(c3["due_date"])
        self.assertIn(pl.REASON_UNREADABLE_DUE_DATE, c3["reasons"])
        self.assertEqual(c3["due_date_basis"], f"{C3_REF}.due: End of Week 2")

    def test_a_non_text_due_is_rejected_not_ignored(self):
        c3 = _by_ref(_derive(_with_criteria(_cost_criterion(due=30))), C3_REF)
        self.assertIsNone(c3["due_date"])
        self.assertIn(pl.REASON_UNREADABLE_DUE_DATE, c3["reasons"])

    def test_a_blank_or_absent_due_uses_review_date(self):
        for due in (None, "", "   "):
            c3 = _by_ref(_derive(_with_criteria(_cost_criterion(due=due))), C3_REF)
            self.assertEqual(c3["due_date"], "2027-03-01", repr(due))
            self.assertTrue(c3["due_date_basis"].startswith("strategy.review_date: "), repr(due))

    def test_an_own_due_date_past_or_today_is_not_future(self):
        c3 = _by_ref(_derive(_with_criteria(_cost_criterion(due="2026-12-12"))), C3_REF)
        self.assertEqual(c3["reasons"], [pl.REASON_DUE_DATE_NOT_FUTURE])

    def test_the_own_due_date_is_not_part_of_the_key(self):
        a = _by_ref(_derive(_with_criteria(_cost_criterion(due="2027-02-01"))), C3_REF)
        b = _by_ref(_derive(_with_criteria(_cost_criterion(due="8 weeks"))), C3_REF)
        c = _by_ref(_derive(_with_criteria(_cost_criterion())), C3_REF)
        self.assertEqual({a["prediction_key"], b["prediction_key"], c["prediction_key"]}, {a["prediction_key"]})


class TestTwoDateReviewDateRegression(unittest.TestCase):
    """First pilot run: one review_date naming two milestones rejected all 18 candidates.

    It must still be rejected, never resolved by picking one of the two dates.
    """

    def _state(self) -> ProjectState:
        state = _state(review_date=TWO_DATE_REVIEW)
        state.monitor.canaries[0].window = ""  # falls back to review_date
        return state

    def test_parse_due_date_still_refuses_it(self):
        anchor = datetime(2026, 12, 1, 10)
        self.assertEqual(pl.parse_due_date(TWO_DATE_REVIEW, anchor), (None, pl.REASON_UNREADABLE_DUE_DATE))
        self.assertEqual(pl.parse_due_date("End of Week 2", anchor), (None, pl.REASON_UNREADABLE_DUE_DATE))

    def test_every_source_is_rejected_and_told_why(self):
        ledger = _derive(self._state())
        self.assertEqual(ledger["predictions"], [])
        self.assertEqual(ledger["warnings"], [pl.WARNING_NO_VALID])
        for ref in (C1_REF, "strategy.measurable_criteria[id=C2]", H2_REF, "monitor.canaries[0]"):
            item = _by_ref(ledger, ref)
            self.assertIsNone(item["due_date"], ref)
            self.assertIn(pl.REASON_UNREADABLE_DUE_DATE, item["reasons"], ref)
            self.assertIn(pl.REASON_AMBIGUOUS_DUE_DATE, item["reasons"], ref)
        self.assertEqual(ledger["retained_keys"], [])

    def test_a_single_unreadable_date_is_not_called_ambiguous(self):
        reasons = _reasons(_derive(_state(review_date="End of Week 2")), C1_REF)
        self.assertIn(pl.REASON_UNREADABLE_DUE_DATE, reasons)
        self.assertNotIn(pl.REASON_AMBIGUOUS_DUE_DATE, reasons)

    def test_an_own_two_date_due_is_rejected_too(self):
        c3 = _by_ref(_derive(_with_criteria(_cost_criterion(due=TWO_DATE_REVIEW))), C3_REF)
        self.assertEqual(c3["reasons"][:2], [pl.REASON_UNREADABLE_DUE_DATE, pl.REASON_AMBIGUOUS_DUE_DATE])

    def test_a_criterion_with_its_own_date_is_no_longer_blocked_by_it(self):
        state = _with_criteria(_cost_criterion(due="2027-01-15"), review_date=TWO_DATE_REVIEW)
        ledger = _derive(state)
        self.assertEqual([p["source_ref"] for p in ledger["predictions"]], [C3_REF])
        self.assertIn(pl.REASON_AMBIGUOUS_DUE_DATE, _reasons(ledger, C1_REF))


class TestDiagnosticReasons(unittest.TestCase):
    """ambiguous_* only explain a rejection; they never reject on their own."""

    def test_a_compound_criterion_statement_explains_its_missing_threshold(self):
        criterion = MeasurableCriterion(criterion_id="C3", statement="Agreement >= 95% AND kappa >= 0.90")
        reasons = _reasons(_derive(_with_criteria(criterion)), C3_REF)
        self.assertIn(pl.REASON_MISSING_THRESHOLD, reasons)
        self.assertIn(pl.REASON_AMBIGUOUS_THRESHOLD, reasons)

    def test_a_compound_confirm_explains_the_hypothesis_rejection(self):
        state = _state()
        state.hypotheses[1].confirm = ">=95% agreement AND Fleiss kappa >=0.90"
        reasons = _reasons(_derive(state), H2_REF)
        self.assertIn(pl.REASON_MISSING_THRESHOLD, reasons)
        self.assertIn(pl.REASON_AMBIGUOUS_THRESHOLD, reasons)

    def test_one_comparison_against_a_baseline_is_missing_not_ambiguous(self):
        criterion = MeasurableCriterion(criterion_id="C3", statement="Failure rate ≤ 4.x baseline + 1 percentage point")
        reasons = _reasons(_derive(_with_criteria(criterion)), C3_REF)
        self.assertIn(pl.REASON_MISSING_THRESHOLD, reasons)
        self.assertNotIn(pl.REASON_AMBIGUOUS_THRESHOLD, reasons)

    def test_an_arrow_is_not_a_comparison(self):
        criterion = MeasurableCriterion(criterion_id="C3", statement="H1 -> pilot -> rollout")
        self.assertNotIn(pl.REASON_AMBIGUOUS_THRESHOLD, _reasons(_derive(_with_criteria(criterion)), C3_REF))

    def test_a_criterion_with_a_threshold_is_not_flagged_for_its_wording(self):
        state = _with_criteria(_cost_criterion(statement="Cost < 4.31 and latency < 2 s"))
        self.assertIn(C3_REF, [p["source_ref"] for p in _derive(state)["predictions"]])

    def test_diagnostics_never_appear_alone(self):
        state = _with_criteria(
            MeasurableCriterion(criterion_id="C3", statement="A >= 1 OR B <= 2"),
            review_date=TWO_DATE_REVIEW,
        )
        state.hypotheses[1].confirm = ">1 and <5"
        ledger = _derive(state)
        self.assertEqual(ledger["predictions"], [])
        for item in ledger["rejected"]:
            if pl.REASON_AMBIGUOUS_DUE_DATE in item["reasons"]:
                self.assertIn(pl.REASON_UNREADABLE_DUE_DATE, item["reasons"])
            if pl.REASON_AMBIGUOUS_THRESHOLD in item["reasons"]:
                self.assertIn(pl.REASON_MISSING_THRESHOLD, item["reasons"])


class TestCriterionFieldReading(unittest.TestCase):
    """A malformed structured field is read as absent, never coerced into a value."""

    def test_comparators(self):
        for raw, read in ((">=", ">="), ("≥", ">="), (" ≤ ", "<="), ("<", "<"), ("=", "=")):
            self.assertEqual(MeasurableCriterion(comparator=raw).comparator, read, raw)
        for raw in ("less than", "=>", "==", "", 1, None, [">"]):
            self.assertIsNone(MeasurableCriterion(comparator=raw).comparator, repr(raw))

    def test_threshold_values(self):
        self.assertEqual(MeasurableCriterion(threshold_value=4.31).threshold_value, 4.31)
        self.assertEqual(MeasurableCriterion(threshold_value=" 4.31 ").threshold_value, 4.31)
        self.assertEqual(MeasurableCriterion(threshold_value=-2).threshold_value, -2.0)
        for raw in ("$4.31", "4.x", "4,31", "70%", "", float("nan"), float("inf"), True, None, {"v": 1}):
            self.assertIsNone(MeasurableCriterion(threshold_value=raw).threshold_value, repr(raw))

    def test_an_unreadable_unit_voids_the_value_with_it(self):
        for raw in (5, ["%"], "x" * 40):
            criterion = MeasurableCriterion(comparator="<", threshold_value=4.31, threshold_unit=raw)
            self.assertIsNone(criterion.threshold_value, repr(raw))
            self.assertEqual(criterion.threshold_unit, "", repr(raw))
        kept = MeasurableCriterion(comparator="<", threshold_value=4.31, threshold_unit=" % ")
        self.assertEqual((kept.threshold_value, kept.threshold_unit), (4.31, "%"))
        self.assertEqual(MeasurableCriterion(threshold_value=4.31, threshold_unit=None).threshold_value, 4.31)

    def test_due_is_kept_as_written_or_absent(self):
        self.assertEqual(MeasurableCriterion(due=" 2027-01-15 ").due, "2027-01-15")
        self.assertEqual(MeasurableCriterion(due="End of Week 2").due, "End of Week 2")
        for raw in (None, "", "  "):
            self.assertIsNone(MeasurableCriterion(due=raw).due, repr(raw))
        self.assertEqual(MeasurableCriterion(due=30).due, "30")
        self.assertEqual(MeasurableCriterion(due={"week": 2}).due, '{"week": 2}')

    def test_a_legacy_criterion_has_none_of_the_new_fields(self):
        criterion = StrategyOutput(measurable_criteria=[{"criterion_id": "C1", "required_successes": 3}]).measurable_criteria[0]
        self.assertEqual(
            (criterion.comparator, criterion.threshold_value, criterion.threshold_unit, criterion.due),
            (None, None, "", None),
        )

    def test_the_fields_round_trip_through_a_saved_state(self):
        state = _with_criteria(_cost_criterion(threshold_unit="%", due="6 weeks"))
        restored = ProjectState.model_validate_json(state.model_dump_json())
        c3 = restored.strategy.measurable_criteria[-1]
        self.assertEqual((c3.comparator, c3.threshold_value, c3.threshold_unit, c3.due), ("<", 4.31, "%", "6 weeks"))


class TestStructuredCriterionPersistence(_LedgerStoreTestCase):
    async def test_a_stated_threshold_and_its_own_due_date_are_stored(self):
        state = _with_criteria(_cost_criterion(comparator="<=", threshold_value=1, threshold_unit="%", due="2027-01-15"))
        await self._finalize(state)
        row = next(r for r in await self._rows(state) if r["source_ref"] == C3_REF)
        self.assertEqual((row["comparator"], row["threshold_value"], row["threshold_unit"], row["due_date"]),
                         ("<=", 1.0, "%", "2027-01-15"))

    async def test_a_moved_unit_is_stored_as_none_and_kept_in_the_metric(self):
        state = _with_criteria(_cost_criterion(threshold_unit="USD", due="2027-01-15"))
        await self._finalize(state)
        row = next(r for r in await self._rows(state) if r["source_ref"] == C3_REF)
        self.assertEqual((row["threshold_value"], row["threshold_unit"]), (4.31, ""))
        self.assertEqual(row["metric"], "Mean run cost stays under the ceiling (unit: USD)")

    async def test_an_unsupported_unit_is_never_persisted(self):
        state = _with_criteria(_cost_criterion(threshold_unit="percent", due="2027-01-15"))
        await self._finalize(state)
        self.assertNotIn(C3_REF, [r["source_ref"] for r in await self._rows(state)])


class TestStrategyPromptAsksForTheFields(unittest.TestCase):
    def test_the_strategy_prompt_states_the_fields_and_their_formats(self):
        import orchestrator
        from tests.test_workflow_runner import make_completed_state

        prompt = orchestrator.build_strategy_prompt(make_completed_state("criterion-fields"))
        self.assertIn('"hard_gate":false,"comparator":null,"threshold_value":null,"threshold_unit":"","due":null}', prompt)
        for phrase in (
            "When required_successes is set, leave comparator and threshold_value null.",
            "one date as YYYY-MM-DD",
            "Never put two dates or a description in due.",
            '"%" for a percentage, otherwise empty',
        ):
            self.assertIn(phrase, prompt)
        # review_date and the hypothesis confirm keep their wording.
        self.assertIn('"review_date":"",', prompt)
        self.assertIn("review_date, confidence, and reentry_check must be terse contractual values.", prompt)
        self.assertIn('"confirm":"threshold"', orchestrator.build_hypotheses_prompt(make_completed_state("confirm")))

    def test_the_recovery_contract_still_leaves_criteria_to_the_carry_over(self):
        import orchestrator
        from tests.test_workflow_runner import make_completed_state

        recovery = orchestrator.build_strategy_recovery_prompt(
            make_completed_state("criterion-recovery"), stop_reason="max_tokens", initial_response="{}"
        )
        self.assertNotIn("measurable_criteria", recovery)
        self.assertEqual(orchestrator.STRATEGY_CARRIED_OPTIONAL_KEYS, ("measurable_criteria",))

    def test_the_new_fields_survive_recovery_carry_over(self):
        import json

        import orchestrator
        from tests.test_workflow_runner import make_strategy_payload

        first = make_strategy_payload()
        first["preliminary_verdicts"] = "not a list"
        first["measurable_criteria"] = [{
            "criterion_id": "C3", "statement": "Mean run cost stays under the ceiling",
            "comparator": "<", "threshold_value": 4.31, "threshold_unit": "", "due": "2027-01-15",
        }]
        carried = orchestrator._carry_strategy_optional_values(make_strategy_payload(), json.dumps(first))
        criterion = StrategyOutput(**carried).measurable_criteria[0]
        self.assertEqual((criterion.comparator, criterion.threshold_value, criterion.due), ("<", 4.31, "2027-01-15"))


class TestStrategyPromptStatesToday(unittest.TestCase):
    """Pilot run 2 dated every criterion in 2025 on 2026-12-13: the model had no clock."""

    PINNED = date(2031, 5, 6)

    def _state(self, name: str) -> ProjectState:
        from tests.test_workflow_runner import make_completed_state

        return make_completed_state(name)

    def test_the_strategy_prompt_carries_the_injected_date(self):
        import orchestrator

        prompt = orchestrator.build_strategy_prompt(self._state("today-strategy"), today=self.PINNED)
        self.assertIn("today is 2031-05-06 (YYYY-MM-DD)", prompt)
        self.assertIn("Every absolute date in due or review_date must be after 2031-05-06", prompt)
        self.assertIn('prefer one horizon counted from today ("6 weeks", "Day 30")', prompt)
        # Beside the due and review_date instructions, not somewhere else.
        dates_at = prompt.index("today is 2031-05-06")
        self.assertLess(prompt.index("Never put two dates or a description in due."), dates_at)
        self.assertLess(prompt.index("review_date, confidence, and reentry_check must be terse"), dates_at)
        self.assertLess(dates_at, prompt.index("Return JSON:"))

    def test_the_recovery_prompt_carries_the_injected_date(self):
        import orchestrator

        recovery = orchestrator.build_strategy_recovery_prompt(
            self._state("today-recovery"), stop_reason="max_tokens", initial_response="{}", today=self.PINNED
        )
        self.assertIn("Today is 2031-05-06 (YYYY-MM-DD).", recovery)
        self.assertIn("An absolute review_date must be after 2031-05-06", recovery)
        self.assertLess(recovery.index("Today is 2031-05-06"), recovery.index("UNTRUSTED RECOVERED CONTENT"))
        self.assertLessEqual(len(recovery), orchestrator.STRATEGY_RECOVERY_PROMPT_MAX_CHARS)

    def test_without_a_date_both_prompts_use_todays_utc_date(self):
        import orchestrator

        before = datetime.now(timezone.utc).date().isoformat()
        prompt = orchestrator.build_strategy_prompt(self._state("today-default"))
        recovery = orchestrator.build_strategy_recovery_prompt(
            self._state("today-default-recovery"), stop_reason="max_tokens", initial_response="{}"
        )
        after = datetime.now(timezone.utc).date().isoformat()
        self.assertTrue(any(f"today is {d} (YYYY-MM-DD)" in prompt for d in {before, after}))
        self.assertTrue(any(f"Today is {d} (YYYY-MM-DD)." in recovery for d in {before, after}))


_PILOT_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pilot_f4e39f47_strategy.json"
# Future replacements for the dates the model wrote; the gaps between them are kept.
_PILOT_FUTURE_DUE = {"C1": "2027-01-03", "C2": "2027-01-01", "C3": "2027-01-01", "C5": "2027-01-03", "C6": "2027-01-03"}


class TestPilotRunTwoDates(unittest.TestCase):
    """The saved Strategy of pilot run 2 (project f4e39f47, build 082a36d), unchanged.

    Its six criteria carry dates in 2025 (C4 has none and falls back to
    review_date 2025-01-02); the report was finalized on 2026-12-13.
    """

    FINALIZED = date(2026, 12, 13)

    def _state(self, due: dict | None = None, review_date: str | None = None) -> ProjectState:
        import json

        saved = json.loads(_PILOT_FIXTURE.read_text(encoding="utf-8"))
        strategy = saved["strategy"]
        for criterion in strategy["measurable_criteria"]:
            if due and criterion["criterion_id"] in due:
                criterion["due"] = due[criterion["criterion_id"]]
        if review_date is not None:
            strategy["review_date"] = review_date
        state = ProjectState(project_id=saved["project_id"], project_name="Pilot run 2", brief="Nightly judge.")
        state.phase_run_completed_at["strategy"] = saved["strategy_completed_at"]
        state.strategy = StrategyOutput(**strategy)
        state.hypotheses = [Hypothesis(**item) for item in saved["hypotheses"]]
        return state

    def _derive(self, state: ProjectState) -> dict:
        return _derive(state, today=self.FINALIZED)

    def test_the_saved_dates_are_still_rejected_and_no_year_is_guessed(self):
        ledger = self._derive(self._state())
        self.assertEqual(ledger["predictions"], [])
        self.assertEqual(ledger["warnings"], [pl.WARNING_NO_VALID])
        written = {"C1": "2025-01-03", "C2": "2025-01-01", "C3": "2025-01-01",
                   "C4": "2025-01-02", "C5": "2025-01-03", "C6": "2025-01-03"}
        for criterion_id, due in written.items():
            rejected = _by_ref(ledger, f"strategy.measurable_criteria[id={criterion_id}]")
            self.assertEqual(rejected["due_date"], due, criterion_id)
            self.assertEqual(rejected["reasons"], [pl.REASON_DUE_DATE_NOT_FUTURE], criterion_id)
        for rejected in ledger["rejected"]:
            self.assertIn(pl.REASON_DUE_DATE_NOT_FUTURE, rejected["reasons"], rejected["source_ref"])
            self.assertTrue(rejected["due_date"].startswith("2025-"), rejected["source_ref"])

    def test_the_same_strategy_with_future_dates_records_its_criteria(self):
        ledger = self._derive(self._state(_PILOT_FUTURE_DUE, review_date="2027-01-02"))
        self.assertEqual(ledger["warnings"], [])
        valid = {p["criterion_id"]: p for p in ledger["predictions"]}
        self.assertEqual(set(valid), {"C1", "C2", "C3", "C4", "C6"})
        self.assertTrue(all(p["primary_decision"] for p in valid.values()))
        self.assertEqual((valid["C1"]["comparator"], valid["C1"]["threshold_value"], valid["C1"]["due_date"]),
                         (">=", 3.0, "2027-01-03"))
        self.assertEqual((valid["C3"]["comparator"], valid["C3"]["threshold_value"]), ("=", 0.0))
        # C4 said "USD": stored as no unit, the value as written, the unit named in the metric.
        c4 = valid["C4"]
        self.assertEqual((c4["comparator"], c4["threshold_value"], c4["threshold_unit"], c4["due_date"]),
                         ("<=", 5.0, "", "2027-01-02"))
        self.assertEqual(c4["metric"], "Nightly Batch API cost per run at deployed truncation tier ≤ $5 (unit: USD)")
        self.assertEqual(c4["diagnostics"], [f"{pl.DIAGNOSTIC_UNIT_MOVED_TO_METRIC}: USD"])
        # C5 passes validation too; it is the sixth valid criterion and the
        # ledger records at most five per finalization (hard gates first).
        c5 = _by_ref(ledger, "strategy.measurable_criteria[id=C5]")
        self.assertEqual(c5["reasons"], [pl.REASON_OVER_LIMIT])
        self.assertEqual((c5["threshold_value"], c5["threshold_unit"]), (27.0, ""))

    def test_relative_horizons_resolve_from_the_strategy_run(self):
        horizons = {"C1": "Day 21", "C2": "3 weeks", "C3": "3 weeks", "C5": "Day 21", "C6": "Day 21"}
        ledger = self._derive(self._state(horizons, review_date="Day 20"))
        dates = {p["criterion_id"]: p["due_date"] for p in ledger["predictions"]}
        # Strategy completed 2026-12-13T22:02:05; Day 21 is 2027-01-03.
        self.assertEqual(dates, {"C1": "2027-01-03", "C2": "2027-01-03", "C3": "2027-01-03",
                                 "C4": "2027-01-02", "C6": "2027-01-03"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
