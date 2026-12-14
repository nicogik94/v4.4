"""Tests for tools/cache_shadow_report.py: replaying the cache shadow log."""
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.cache import CacheShadowLog  # noqa: E402
from tools.cache_shadow_report import load_records, main, summarize  # noqa: E402

T0 = 1_797_000_000.0


def _write(log: CacheShadowLog, offset: float, key: str, *, ok=True, cost=0.1, status="disabled", lookup=None):
    """``offset`` is when the call completed; ``lookup`` when it looked up the
    cache (default: the same instant)."""
    log.record(
        key=key,
        phase="audit",
        cache_status=status,
        ok=ok,
        cost_usd=cost,
        lookup_at=None if lookup is None else T0 + lookup,
        now=T0 + offset,
    )


class TestCacheShadowReport(unittest.TestCase):
    def _summary(self, rows, ttl=300):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "log.jsonl")
            log = CacheShadowLog(path)
            for row in rows:
                _write(log, *row[:2], **(row[2] if len(row) > 2 else {}))
            with open(path, encoding="utf-8") as handle:
                records, skipped = load_records(handle)
        self.assertEqual(skipped, 0)
        return summarize(records, ttl_seconds=ttl)

    def test_no_repeated_key_means_no_hit_and_no_interval(self):
        summary = self._summary([(0, "a"), (10, "b"), (20, "c")])

        self.assertEqual(summary["calls"], 3)
        self.assertEqual(summary["would_hit"], 0)
        self.assertEqual(summary["hit_rate_pct"], 0.0)
        self.assertEqual(summary["repeats"], 0)
        self.assertIsNone(summary["median_repeat_interval_seconds"])
        self.assertEqual(summary["saved_usd"], 0.0)

    def test_a_repeat_inside_the_ttl_hits_and_one_outside_it_does_not(self):
        summary = self._summary([(0, "a"), (100, "a"), (1000, "a"), (1100, "b")])

        self.assertEqual(summary["would_hit"], 1)
        self.assertEqual(summary["hit_rate_pct"], 25.0)
        self.assertEqual(summary["repeats"], 2)
        self.assertEqual(summary["median_repeat_interval_seconds"], 500.0)
        self.assertEqual(summary["saved_usd"], 0.1)
        self.assertEqual(summary["cost_without_cache_usd"], 0.4)
        self.assertEqual(summary["saved_pct"], 25.0)

    def test_a_failed_call_is_not_stored_so_its_repeat_misses(self):
        summary = self._summary([(0, "a", {"ok": False, "cost": 0.0}), (10, "a")])

        self.assertEqual(summary["would_hit"], 0)
        self.assertEqual(summary["repeats"], 1)

    def test_a_hit_does_not_extend_the_stored_entry(self):
        summary = self._summary([(0, "a"), (200, "a"), (350, "a")])

        # The entry stored at 0 expires at 300; the hit at 200 does not refresh
        # it, so the call at 350 misses — as in InMemorySemanticCache.
        self.assertEqual(summary["would_hit"], 1)

    def test_a_real_hit_counts_the_stored_call_cost_as_saved(self):
        summary = self._summary([(0, "a"), (30, "a", {"status": "hit", "cost": 0.0})])

        self.assertEqual(summary["would_hit"], 1)
        self.assertEqual(summary["saved_usd"], 0.1)
        self.assertEqual(summary["cost_without_cache_usd"], 0.2)

    def test_a_hit_on_a_call_that_reached_the_provider_saves_that_call_cost(self):
        summary = self._summary([(0, "a", {"cost": 0.10}), (10, "a", {"cost": 0.02})])

        self.assertEqual(summary["would_hit"], 1)
        self.assertEqual(summary["cost_without_cache_usd"], 0.12)
        self.assertEqual(summary["saved_usd"], 0.02)

    def test_overlapping_calls_both_miss_because_neither_was_stored_yet(self):
        summary = self._summary([
            (10, "a", {"lookup": 0}),
            (11, "a", {"lookup": 1}),
            (25, "a", {"lookup": 20}),
        ])

        # Both lookups at 0 and 1 happen before the first response is stored
        # at 10; only the lookup at 20 finds an entry.
        self.assertEqual(summary["would_hit"], 1)
        self.assertEqual(summary["repeats"], 2)
        self.assertEqual(summary["median_repeat_interval_seconds"], 10.0)

    def test_the_ttl_runs_from_when_the_response_was_stored(self):
        summary = self._summary([(100, "a", {"lookup": 0}), (395, "a", {"lookup": 395})])

        # Stored at 100, so it is still fresh at 395 with a 300 s TTL.
        self.assertEqual(summary["would_hit"], 1)

    def test_a_ttl_of_zero_or_less_never_expires_like_the_runtime_cache(self):
        for ttl in (0, -1):
            with self.subTest(ttl=ttl):
                summary = self._summary([(0, "a"), (100_000, "a")], ttl=ttl)
                self.assertEqual(summary["would_hit"], 1)

    def test_a_line_without_a_lookup_time_looked_up_when_it_completed(self):
        records, skipped = load_records(['{"ts": "2026-12-14T00:00:10+00:00", "key": "a", "ok": true}'])

        self.assertEqual(skipped, 0)
        self.assertEqual(records[0]["lookup"], records[0]["completed"])

    def test_unreadable_lines_are_skipped_and_counted(self):
        records, skipped = load_records(['{"ts": "2026-12-14T00:00:00+00:00", "key": "a"}', "not json", "{}", ""])

        self.assertEqual(len(records), 1)
        self.assertEqual(skipped, 2)

    def test_main_prints_json_and_reports_a_missing_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "log.jsonl")
            log = CacheShadowLog(path)
            _write(log, 0, "a")
            _write(log, 5, "a")
            out = StringIO()
            with redirect_stdout(out):
                code = main([path, "--json"])
            missing = main([str(Path(tmp) / "absent.jsonl")])

        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["would_hit"], 1)
        self.assertEqual(missing, 1)


class TestCacheShadowLogConfig(unittest.TestCase):
    def test_the_shadow_log_is_off_unless_a_path_is_configured(self):
        import llm_client
        from config import RUNTIME_LAYER

        original = RUNTIME_LAYER.cache_shadow_log_path
        try:
            RUNTIME_LAYER.cache_shadow_log_path = ""
            self.assertIsNone(llm_client._get_cache_shadow_log())
            RUNTIME_LAYER.cache_shadow_log_path = "/tmp/x.jsonl"
            self.assertEqual(llm_client._get_cache_shadow_log().path, "/tmp/x.jsonl")
        finally:
            RUNTIME_LAYER.cache_shadow_log_path = original


if __name__ == "__main__":
    unittest.main()
