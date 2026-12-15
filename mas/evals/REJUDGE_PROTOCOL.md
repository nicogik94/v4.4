# Per-requirement judge promotion protocol v1

The repository owner chose the existing provisional settings for this measurement
and authorized preparation of this protocol. The owner decides whether to adopt
the judge after reviewing the evidence. Gate A continues to use the holistic judge.

## Before measuring

Use the merged revision of this protocol for both runs and the comparison.
Record the revision, owner confirmation, and source artifact ID before scoring.
Check that the artifact came from the Gate A run on PR #145 at
`a4a35556efe6907aef284787d7a69cf7e069ba67`. The report does not authenticate
the PR number. Keep all 12 saved outputs (G01–G12) unchanged. They were held
out from tuning. Do not tune the prompt, scoring rules, or labels on them.

| Setting | Locked value for both runs | Chosen by |
|---|---|---|
| Quality / coverage | 0.4 / 0.6 | Repository owner |
| Wrong domain / recommended forbidden term caps | 60 / 40 | Repository owner |
| Minimum judge score | 65 inclusive | Repository owner |
| Design and model | `a`, Anthropic `claude-sonnet-4-6`, temperature 0, 2000 output tokens | Existing rejudge configuration |

Keeping these values removes the opportunity to choose a better-looking
configuration after seeing results. They have yet to be calibrated for Gate A.
Use the unchanged system and per-case prompts. Disable the response cache.
Preserve two independent original run directories. A rescore only reuses evidence.

**Spending requires separate owner authorization for each run** after showing
the diff and cost estimate. Budget for both runs combined is USD 2.00.
Use the same private directory outside the checkout for both runs. The
promotion mode allocates up to USD 1.00 per run. Unused funds stay unused.
A new directory starts a separate pair. Never move, clear or recreate the
directory to repeat a run. No new Gate A run, injected cases or paid tie-breaks.

### Check the cost before each run

From `mas/`, these commands make no provider calls and create no files.

```sh
python -m evals.rejudge --report REPORT --out PAIR --promotion-run 1 --max-usd 1
python -m evals.rejudge --report REPORT --out PAIR --promotion-run 2 --max-usd 1
```

For PR #145, Gate A artifact `16712710653` from run `49198211863` gives an
estimated USD 0.76 per run and USD 0.999921 with maximum output and estimated
input. The default retry policy would give USD 14.16. Keep the USD 1 limit
even if a future estimate exceeds it.

Only after separate authorization for the selected run, append `--spend` to
**that command alone**. The program claims `PAIR/run-1` or `PAIR/run-2` before
the first call. An existing slot blocks repetition, including after a crash.
Run 2 checks the first run's completion, input fingerprint and recorded spend.
Keep both directories and any partial evidence private.

- Only the 12 original design A cases are eligible. Each has at most one
  Anthropic request, with no gateway or SDK retries, redirection, fallback,
  response cache or prompt cache. Gate A retains its normal settings.
- The initial check prices the full set at maximum output and the existing
  input estimate of three characters per token. Before each request the
  program separately reserves one input token per UTF-8 byte plus 4,096 for
  framing and all 2,000 output tokens. It checks observed usage against the
  [Sonnet 4.6 rates](https://platform.claude.com/docs/en/about-claude/pricing)
  of USD 3 and USD 15 per million input and output tokens, respectively.
  Only reconciled usage releases the rest of the reservation.
- Exit 2 means stop. An error, unknown cost or insufficient balance prevents
  further calls. Check the summary and reconcile any uncertain spend against
  the provider account before deciding how to proceed. A crash may leave
  only the claimed directory. Never count missing usage as a free request.
- This local limit assumes those rates and text tokenization within the
  reservation. It cannot enforce the provider's invoice, other processes'
  spending or runs started in a different directory.

## Compare locally

From `mas/`, run the following against the original report and the two saved
rejudges in order (`PAIR/run-1`, then `PAIR/run-2`). The command reads files
and writes JSON to stdout. No API key is needed.

```sh
python -m evals.compare_rejudges --report REPORT RUN1 RUN2
python -m evals.compare_rejudges --report REPORT RUN1 RUN2 --reviews reviews.json
```

The comparator checks the source outputs, prompts, effective model, configuration
and all twelve case IDs. It replays the raw responses locally and checks the
recorded case verdicts against the deterministic checks and judge scores.
It compares the final case `passed` flags, so matching failures count as agreement.
A missing case, repeated run, rescore, fallback, truncated response, provider
error, checker fault, unknown price or inconsistent evidence invalidates the pair.
Historical runs lacking the new evidence cannot establish this protocol.

## Classify each failure in each run

1. If the case would still fail with a judge score of 100, a separate check
   already fails. Record `independent_failure`. For example, a domain mismatch
   alone blocks the case even if a citation also broke.
2. With all other checks passing, unreadable judge JSON scores zero and counts
   as `format_only` under the existing promotion rule. Readable JSON that fails
   schema validation is `invalid_schema`. It remains unresolved because the
   missing judgment cannot be inferred.
3. For each remaining `needs_review`, compare the rejected passages to the
   exact input visible to the judge. Record the requirement IDs, rejected text,
   in-scope source location and the score before and after correcting only
   quotation errors. Examples include copied JSON keys and a near-verbatim
   copy that can be located unambiguously. Keep ratings, verdicts, labels,
   output, caps and thresholds fixed. Work on a copy. Never edit a run.
4. Mark `format_only` if the correction alone would turn failure into a pass.
   Mark `substantive` when a documented independent deficiency still fails the
   case, such as missing required content or a quality score too low to pass
   even with corrected coverage. A located passage must support its requirement.
   Otherwise record `ambiguous`. Ask an independent reviewer to check ambiguous
   cases against the same rule. Unresolved cases block promotion.

Copy the two ordered `summaries` hashes from the first comparison into the local
review file. Each key identifies the run number and case. A classification applies
only to that failure. The tool checks attribution and evidence fields. The reviewer
is responsible for their accuracy. Keep the raw summaries and review file private.

```json
{
  "summaries": ["<first summary SHA-256>", "<second summary SHA-256>"],
  "failures": {
    "1/G02": {
      "classification": "ambiguous",
      "reviewer": "<reviewer>",
      "evidence": "<requirement, location, score calculation and reason>"
    }
  }
}
```

## Decide and record

| Exit | Meaning | Owner action |
|---|---|---|
| 0 | 12/12 agreements, zero format-only failures, no unresolved reviews and spend ≤ USD 2 | Review eligibility and decide whether to propose a separate Gate A change. |
| 1 | At least one disagreement, format-only failure, unresolved review or budget overrun | Defer. Record affected cases and reasons. Complete missing reviews offline. |
| 2 | Invalid or incomparable evidence | Keep Gate A unchanged. Check the artifacts and record any remaining gap. |

A single disagreement or format-only failure blocks promotion even if the overall
pass rate looks good. Count a format-only case once across the pair and retain both
run classifications. No automatic rerun or promotion follows any result.

By **2027-01-15**, commit a decision note for either outcome. Include the
source and protocol revisions, configuration and approver, per-case results,
disagreements, failure classifications, costs, verdict and rationale. If deferred,
record what must change and when to review again. Document the unknown rate of
bad outputs passing and the risk of real quotations that fail to prove the
requirement. Reproducibility alone cannot establish either error rate.
