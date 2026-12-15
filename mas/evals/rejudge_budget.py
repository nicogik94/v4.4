"""One paid attempt per case for the two separately authorized promotion runs."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from decimal import Decimal
from functools import partial
from pathlib import Path

import anthropic
import httpx

import llm_client
from config import ModelConfig, Provider, REQUEST_TIMEOUT
from extensions.runtime import GatewayRequest, RoutingContext
from runtime.provider_gateway import DefaultProviderGateway

MODEL = "claude-sonnet-4-6"
MAX_TOKENS = 2000
CASE_IDS = tuple(f"G{i:02}" for i in range(1, 13))
PAIR_USD = Decimal("2.00")
RUN_USD = PAIR_USD / 2
RUN_LIMIT = int(RUN_USD * 1_000_000)
# At these prices a token costs an integral number of millionths of a dollar.
INPUT_RATE, OUTPUT_RATE = 3, 15
# Text only, one system block and one user message. Allow one token per
# UTF-8 byte plus additional room for message framing. This is a conservative
# local reservation, not a provider guarantee about tokenization or billing.
FRAMING_TOKENS = 4096


def price(input_tokens: int, output_tokens: int) -> int:
    return input_tokens * INPUT_RATE + output_tokens * OUTPUT_RATE


def reservation(system: str, prompt: str) -> int:
    return price(len(system.encode()) + len(prompt.encode()) + FRAMING_TOKENS, MAX_TOKENS)


def check_pricing(prices: dict) -> None:
    runtime = llm_client.MODEL_PRICING_USD_PER_MTOK.get(MODEL, {})
    if (prices.get(MODEL) != (INPUT_RATE, OUTPUT_RATE)
            or (runtime.get("input"), runtime.get("output")) != (INPUT_RATE, OUTPUT_RATE)):
        raise ValueError("missing or changed promotion pricing")


def validate_usage(row: dict, reserved: int) -> int:
    """Release unused funds only for an independently priced, observed response."""
    record = row["rejudge"]["provenance"]["judge"]
    saved = row["rejudge"]["judge_verdicts"]
    if (row["outcome"] not in ("scored", "parse_error") or row["invalid_reason"]
            or not record["response_ok"] or record["effective_model"]["value"] != MODEL
            or record["effective_model"]["status"] != "valid"
            or record["attempt_count"] != 1 or record["invocation_count"] != 1
            or record["fallback_used"] or record["used_provider"] != "anthropic"
            or saved["model_used"] != MODEL or saved["stop_reason"] != "end_turn"):
        raise ValueError("incomplete or invalid single-attempt judgment")
    for key in ("input_tokens", "output_tokens"):
        observed = record[key]
        if (observed["status"] != "valid" or type(observed["value"]) is not int
                or observed["value"] <= 0 or observed["value"] != saved[key]):
            raise ValueError(f"missing or inconsistent {key}")
    amount = price(saved["input_tokens"], saved["output_tokens"])
    if (saved["output_tokens"] > MAX_TOKENS or amount > reserved
            or saved["cost_usd"] != amount / 1_000_000 or row["usd"] != saved["cost_usd"]):
        raise ValueError("cost inconsistent with usage or above reservation")
    return amount


def check_completed(summary: dict, run: int, fingerprint: str) -> None:
    """Reconcile the first run before allowing run 2, and both during comparison."""
    entry = summary["budget"]
    rows = summary["cases"]
    if (entry["run"] != run or entry["complete"] is not True or entry["stopped"]
            or entry["reserved_microusd"] != 0 or entry["source_sha256"] != fingerprint
            or not summary["run_id"] or summary["notes"] or summary["usd_unpriced_cases"]
            or sorted(row["case_id"] for row in rows) != list(CASE_IDS)):
        raise ValueError(f"expected a complete promotion run {run} on the same inputs")
    spent = sum(validate_usage(row, RUN_LIMIT) for row in rows)
    if (spent != entry["spent_microusd"] or not 0 < spent <= entry["limit_microusd"] <= RUN_LIMIT
            or summary["usd_actual"] != round(sum(row["usd"] for row in rows), 4)):
        raise ValueError(f"inconsistent promotion budget for run {run}")


@dataclass
class Budget:
    run: int
    limit_microusd: int
    source_sha256: str
    previous_run_id: str | None = None
    spent_microusd: int = 0
    reserved_microusd: int = 0
    stopped: str = ""

    def claim(self, directory: Path) -> None:
        """An interrupted or concurrent process cannot reuse this slot."""
        if self.run == 2:
            first = json.loads((directory.parent / "run-1" / "summary.json").read_bytes())
            check_completed(first, 1, self.source_sha256)
            self.previous_run_id = first["run_id"]
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)

    def reserve(self, amount: int) -> bool:
        if amount <= 0 or self.stopped or self.reserved_microusd:
            raise ValueError("invalid or outstanding reservation")
        if self.spent_microusd + amount > self.limit_microusd:
            self.stopped = "insufficient remaining budget for the next request"
            return False
        self.reserved_microusd = amount
        return True

    def settle(self, row: dict) -> None:
        try:
            amount = validate_usage(row, self.reserved_microusd)
        except (KeyError, TypeError, ValueError) as exc:
            # A timeout or a missing counter cannot establish zero spend.
            self.stopped = f"unreconciled request for {row['case_id']}: {exc}"
            row["usd"] = None
            return
        self.spent_microusd += amount
        self.reserved_microusd = 0

    def summary(self) -> dict:
        return {**asdict(self), "complete": not self.stopped and not self.reserved_microusd}


async def call_once(phase, system, prompt, *, config_override, project_id):
    """Keep the usual gateway and provenance, with a private, retry-free client."""
    used = False

    def allow_primary(config):
        nonlocal used
        if used or config != ModelConfig(Provider.ANTHROPIC, MODEL, MAX_TOKENS, 0.0):
            return {"reason": "promotion allows only one attempt on the configured judge"}
        used = True
        return None

    # A redirect can replay a POST even when SDK retries are off. Keep the
    # client's lifetime, redirect policy and retry count local to this request.
    async with anthropic.AsyncAnthropic(
        api_key=llm_client.ANTHROPIC_API_KEY, base_url="https://api.anthropic.com",
        timeout=REQUEST_TIMEOUT, max_retries=0,
        http_client=httpx.AsyncClient(follow_redirects=False),
    ) as client:
        gateway = DefaultProviderGateway(
            anthropic_executor=partial(llm_client._call_anthropic_with_client, client, cache_system=False),
            openai_executor=llm_client._call_openai,
            cache=llm_client.NoOpSemanticCache(), breaker=llm_client._breaker,
            provider_availability={Provider.ANTHROPIC.value: True, Provider.OPENAI.value: False},
            max_retries=1,  # Gateway counts the initial request as a try.
        )
        result = await gateway.call(
            GatewayRequest(phase, system, prompt, routing_context=RoutingContext(phase=phase),
                           allow_cache=False, project_id=project_id),
            config_override=config_override, before_attempt=allow_primary,
        )
    return llm_client.LLMResponse(ok=not result.error, **asdict(result))
