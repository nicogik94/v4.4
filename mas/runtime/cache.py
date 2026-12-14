"""Semantic cache implementations for the runtime gateway."""
from __future__ import annotations

import copy
import json
import logging
import os
import time
from datetime import datetime, timezone

from extensions.runtime import CacheLookupResult, GatewayResponse

logger = logging.getLogger(__name__)


class NoOpSemanticCache:
    def get(self, key: str) -> CacheLookupResult:
        return CacheLookupResult(hit=False, response=None)

    def put(self, key: str, response: GatewayResponse, ttl_seconds: int = 0) -> None:
        return None


class InMemorySemanticCache:
    def __init__(self):
        self._entries: dict[str, tuple[float, GatewayResponse]] = {}

    def get(self, key: str) -> CacheLookupResult:
        entry = self._entries.get(key)
        if entry is None:
            return CacheLookupResult(hit=False, response=None)
        expires_at, response = entry
        if expires_at and expires_at < time.time():
            self._entries.pop(key, None)
            return CacheLookupResult(hit=False, response=None)
        return CacheLookupResult(hit=True, response=copy.deepcopy(response))

    def put(self, key: str, response: GatewayResponse, ttl_seconds: int = 0) -> None:
        expires_at = time.time() + ttl_seconds if ttl_seconds > 0 else 0.0
        self._entries[key] = (expires_at, copy.deepcopy(response))


class CacheShadowLog:
    """Append one JSON line per gateway call, cache enabled or not.

    Each line holds the call's cache key (already a SHA-256 hex digest, so no
    prompt text), when its cache lookup happened (``lookup_ts``) and when it
    completed (``ts``, also when a response would be stored), in UTC, its
    phase, cache status, whether it succeeded and the cost it reported. That is enough to measure, from real runs, how
    often an exact-match cache would hit and what it would save, without
    turning the cache on (tools/cache_shadow_report.py).

    Writing must never affect the call: any failure is logged at debug level
    and dropped.
    """

    def __init__(self, path: str):
        self.path = path

    def record(
        self,
        *,
        key: str,
        phase: str,
        cache_status: str,
        ok: bool,
        cost_usd: float,
        lookup_at: float | None = None,
        now: float | None = None,
    ) -> None:
        completed_at = time.time() if now is None else now
        line = json.dumps(
            {
                "ts": datetime.fromtimestamp(completed_at, tz=timezone.utc).isoformat(),
                "lookup_ts": datetime.fromtimestamp(
                    completed_at if lookup_at is None else lookup_at, tz=timezone.utc
                ).isoformat(),
                "key": key,
                "phase": phase,
                "cache_status": cache_status,
                "ok": bool(ok),
                "cost_usd": float(cost_usd or 0.0),
            },
            sort_keys=True,
        )
        try:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception as exc:  # noqa: BLE001 - shadow logging is best-effort
            logger.debug("cache shadow log write failed (%s)", type(exc).__name__)
