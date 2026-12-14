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


def _write(log: CacheShadowLog, offset: float, key: str, *, ok=True, cost=0.1, status="disabled"):
    log.record(key=key, phase="audit", cache_status=status, ok=ok, cost_usd=cost, now=T0 + offset)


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
