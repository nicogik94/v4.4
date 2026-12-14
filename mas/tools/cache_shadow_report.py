"""Measure, from the cache shadow log, what an exact-match cache would do.

The gateway writes one JSON line per call to CACHE_SHADOW_LOG_PATH
(runtime.cache.CacheShadowLog), with the cache on or off. This replays those
lines through the same rules as runtime.cache.InMemorySemanticCache: a call
hits when, at its lookup time, an earlier successful call with the same key
had completed (and so been stored) no longer than the TTL before; a TTL of 0
or less never expires; a hit does not refresh the stored entry. Two calls
whose lookups both happen before either completes both miss.

Makes no provider call. Usage, from mas/:

    python tools/cache_shadow_report.py cache_shadow/cache_shadow.jsonl
    python tools/cache_shadow_report.py cache_shadow/cache_shadow.jsonl --ttl 300 --json
"""
from __future__ import annotations

import argparse
import heapq
import json
import math
import statistics
import sys
from datetime import datetime
from typing import Any, Iterable


def _parse_ts(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def load_records(lines: Iterable[str]) -> tuple[list[dict[str, Any]], int]:
    """Parse the log's lines. Returns the records in lookup order and how many
    lines were skipped as unreadable. A line without ``lookup_ts`` is taken to
    have looked up the cache when it completed."""
    records: list[dict[str, Any]] = []
    skipped = 0
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
            completed = _parse_ts(item["ts"])
            record = {
                "lookup": _parse_ts(item["lookup_ts"]) if item.get("lookup_ts") else completed,
                "completed": completed,
                "key": str(item["key"]),
                "cache_status": str(item.get("cache_status", "")),
                "ok": bool(item.get("ok", False)),
                "cost_usd": float(item.get("cost_usd", 0.0) or 0.0),
            }
        except (ValueError, KeyError, TypeError):
            skipped += 1
            continue
        records.append(record)
    records.sort(key=lambda r: (r["lookup"], r["completed"]))
    return records, skipped


def summarize(records: list[dict[str, Any]], ttl_seconds: int = 300) -> dict[str, Any]:
    """Replay the records through an exact-match cache with ``ttl_seconds``."""
    stored: dict[str, tuple[float, float]] = {}  # key -> (expires_at, cost of the stored call)
    pending: list[tuple[float, int, str, float]] = []  # completions not yet stored
    last_lookup: dict[str, float] = {}
    would_hit = 0
    saved_usd = 0.0
    cost_without_cache = 0.0
    intervals: list[float] = []

    for seq, record in enumerate(sorted(records, key=lambda r: (r["lookup"], r["completed"]))):
        key, lookup = record["key"], record["lookup"]
        # The real cache stores a response when its call completes: apply every
        # completion that happened by this lookup, in completion order.
        while pending and pending[0][0] <= lookup:
            completed, _, stored_key, cost = heapq.heappop(pending)
            expires = completed + ttl_seconds if ttl_seconds > 0 else math.inf
            stored[stored_key] = (expires, cost)

        if key in last_lookup:
            intervals.append(lookup - last_lookup[key])
        last_lookup[key] = lookup

        entry = stored.get(key)
        if entry is not None and lookup <= entry[0]:
            would_hit += 1
            # A call that reached the provider shows what this call cost, so
            # that is what a hit would have saved. One the real cache served
            # reports no cost of its own; the stored call's cost stands in.
            saved = record["cost_usd"] if record["cache_status"] != "hit" else entry[1]
            saved_usd += saved
            cost_without_cache += saved
            continue
        cost_without_cache += record["cost_usd"]
        if record["ok"] and record["cache_status"] != "hit":
            heapq.heappush(pending, (record["completed"], seq, key, record["cost_usd"]))

    calls = len(records)
    return {
        "calls": calls,
        "distinct_keys": len(last_lookup),
        "ttl_seconds": ttl_seconds,
        "would_hit": would_hit,
        "hit_rate_pct": round(100.0 * would_hit / calls, 2) if calls else None,
        "repeats": len(intervals),
        "median_repeat_interval_seconds": round(statistics.median(intervals), 1) if intervals else None,
        "cost_without_cache_usd": round(cost_without_cache, 4),
        "saved_usd": round(saved_usd, 4),
        "saved_pct": round(100.0 * saved_usd / cost_without_cache, 2) if cost_without_cache else None,
    }


def _render(summary: dict[str, Any], skipped: int) -> str:
    def show(value: Any, suffix: str = "") -> str:
        return "n/a" if value is None else f"{value}{suffix}"

    lines = [
        f"calls: {summary['calls']} ({summary['distinct_keys']} distinct keys)",
        f"would hit with TTL {summary['ttl_seconds']} s: {summary['would_hit']} "
        f"({show(summary['hit_rate_pct'], ' %')})",
        f"repeated keys: {summary['repeats']}; median interval between repeats: "
        f"{show(summary['median_repeat_interval_seconds'], ' s')}",
        f"cost without cache: {summary['cost_without_cache_usd']} USD; "
        f"saved: {summary['saved_usd']} USD ({show(summary['saved_pct'], ' %')})",
    ]
    if skipped:
        lines.append(f"unreadable lines skipped: {skipped}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path", help="the cache shadow log (JSONL)")
    parser.add_argument("--ttl", type=int, default=300, help="cache TTL in seconds (default 300; 0 or less never expires)")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = parser.parse_args(argv)

    try:
        with open(args.path, encoding="utf-8") as handle:
            records, skipped = load_records(handle)
    except FileNotFoundError:
        print(f"no shadow log at {args.path}", file=sys.stderr)
        return 1
    summary = summarize(records, ttl_seconds=args.ttl)
    if args.json:
        print(json.dumps({**summary, "unreadable_lines": skipped}, indent=2, sort_keys=True))
    else:
        print(_render(summary, skipped))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
