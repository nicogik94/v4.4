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


if __name__ == "__main__":
    unittest.main(verbosity=2)
