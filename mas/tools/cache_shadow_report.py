"""Measure, from the cache shadow log, what an exact-match cache would do.

The gateway writes one JSON line per call to CACHE_SHADOW_LOG_PATH
(runtime.cache.CacheShadowLog), with the cache on or off. This replays those
lines through the same rules as runtime.cache.InMemorySemanticCache: a call
hits when an earlier successful call with the same key was stored less than
the TTL before it; a hit does not refresh the stored entry.

Makes no provider call. Usage, from mas/:

    python tools/cache_shadow_report.py cache_shadow/cache_shadow.jsonl
    python tools/cache_shadow_report.py cache_shadow/cache_shadow.jsonl --ttl 300 --json
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime
from typing import Any, Iterable


def _parse_ts(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def load_records(lines: Iterable[str]) -> tuple[list[dict[str, Any]], int]:
    """Parse the log's lines. Returns the records in time order and how many
    lines were skipped as unreadable."""
    records: list[dict[str, Any]] = []
    skipped = 0
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
            record = {
                "t": _parse_ts(item["ts"]),
                "key": str(item["key"]),
                "cache_status": str(item.get("cache_status", "")),
                "ok": bool(item.get("ok", False)),
                "cost_usd": float(item.get("cost_usd", 0.0) or 0.0),
            }
        except (ValueError, KeyError, TypeError):
            skipped += 1
            continue
        records.append(record)
    records.sort(key=lambda r: r["t"])
    return records, skipped


def summarize(records: list[dict[str, Any]], ttl_seconds: int = 300) -> dict[str, Any]:
    """Replay the records through an exact-match cache with ``ttl_seconds``."""
    stored: dict[str, tuple[float, float]] = {}  # key -> (expires_at, cost of the stored call)
    last_seen: dict[str, float] = {}
    would_hit = 0
    saved_usd = 0.0
    cost_without_cache = 0.0
    intervals: list[float] = []

    for record in records:
        key, t = record["key"], record["t"]
        if key in last_seen:
            intervals.append(t - last_seen[key])
        last_seen[key] = t

        entry = stored.get(key)
        if entry is not None and t < entry[0]:
            would_hit += 1
            saved_usd += entry[1]
            cost_without_cache += entry[1]
            continue
        # A call that was served from the real cache reports no cost of its
        # own; outside the window above it can only come from a log written
        # with a longer TTL, and its cost is unknown here.
        cost_without_cache += record["cost_usd"]
        if record["ok"] and record["cache_status"] != "hit":
            stored[key] = (t + ttl_seconds, record["cost_usd"])

    calls = len(records)
    return {
        "calls": calls,
        "distinct_keys": len(last_seen),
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
    parser.add_argument("--ttl", type=int, default=300, help="cache TTL in seconds (default 300)")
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
