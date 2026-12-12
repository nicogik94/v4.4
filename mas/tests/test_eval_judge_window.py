"""Saved case outputs and the judge window are observational.

They must describe exactly what the judge input contains, and they
must never change a case's verdict or the summary's pass/fail fields.
"""
import asyncio
import json
import sys
from dataclasses import asdict
from datetime import datetime

import pytest

import evals.run_evals as eval_runner
from evals.judge_window import (
    PHASE_ABSENT,
    PHASE_EXCLUDED,
    PHASE_FULL,
    PHASE_PARTIAL,
    STATUS_COMPUTED,
    describe_judge_window,
    format_judge_window,
)
from evals.run_evals import (
    JUDGE_INPUT_MAX_CHARS,
    REAL_CASE_PHASES,
    CaseResult,
    _compact_output_for_judge,
    aggregate_summaries,
    build_judge_window,
    case_output_path,
    collect_case_outputs,
    load_cases,
    pass_fail,
    summarize_results,
    write_summary,
)


def _output(sizes: dict[str, int]) -> dict:
    """A case output whose phases serialize to roughly the given sizes."""
    output = {"project_id": "eval-GXX", "brief": "not in the judge view"}
    for phase, size in sizes.items():
        output[phase] = {"text": "x" * size}
    return output


def _judge_slice(output: dict) -> str:
    # Exactly what judge_case() sends, re-derived independently.
    return json.dumps(_compact_output_for_judge(output), default=str)[:JUDGE_INPUT_MAX_CHARS]


# A phase that alone overflows the judge's bound, whatever the bound is set to.
# Sized from the bound so the tests below keep exercising a real cut if it moves.
OVERFLOWING_PHASE_CHARS = JUDGE_INPUT_MAX_CHARS + 4_000

# The largest size of each phase in Gate A run 48824788635 (the eleven cases
# that ran every phase). Together they make a view larger than any real case.
GATE_A_LARGEST_PHASE_CHARS = {
    "classify": 4_711,
    "hypotheses": 16_781,
    "gauntlet": 11_459,
    "audit": 18_009,
    "strategy": 13_355,
}


def test_a_full_size_case_is_seen_whole():
    output = _output(GATE_A_LARGEST_PHASE_CHARS)

    window = build_judge_window(output)

    assert window["truncated"] is False
    assert window["cut_in_phase"] is None
    assert window["fully_visible_phases"] == list(REAL_CASE_PHASES)
    assert window["partially_visible_phases"] == window["excluded_phases"] == []
    assert window["post_truncation_chars"] == window["pre_truncation_chars"]
    assert _judge_slice(output) == json.dumps(_compact_output_for_judge(output), default=str)


def test_offsets_match_the_real_serialization():
    compact = {
        "classify": {"domain": "Complex", "note": "ñandú – “quoted”"},
        "hypotheses": [{"id": "H1", "at": datetime(2026, 12, 10)}],
        "strategy": {"executive_strategy": "act"},
    }
    serialized = json.dumps(compact, default=str)

    window = describe_judge_window(compact, max_chars=10_000)

    assert window["status"] == STATUS_COMPUTED
    assert window["pre_truncation_chars"] == len(serialized)
    for item in window["phases"]:
        value = compact[item["phase"]]
        assert serialized[item["value_start"]:item["value_end"]] == json.dumps(value, default=str)


def test_cut_inside_hypotheses_excludes_everything_after_it():
    output = _output(
        {
            "classify": 1_000,
            "hypotheses": OVERFLOWING_PHASE_CHARS,
            "gauntlet": 5_000,
            "audit": 5_000,
            "strategy": 5_000,
        }
    )

    window = build_judge_window(output)

    assert window["truncated"] is True
    assert window["post_truncation_chars"] == JUDGE_INPUT_MAX_CHARS
    assert window["cut_in_phase"] == "hypotheses"
    assert window["fully_visible_phases"] == ["classify"]
    assert window["partially_visible_phases"] == ["hypotheses"]
    assert window["excluded_phases"] == ["gauntlet", "audit", "strategy"]

    by_phase = {item["phase"]: item for item in window["phases"]}
    hyp = by_phase["hypotheses"]
    # The visible part of the cut phase is exactly what the judge's slice holds.
    assert _judge_slice(output)[hyp["value_start"]:] == json.dumps(output["hypotheses"])[: hyp["visible_chars"]]
    assert hyp["value_start"] + hyp["visible_chars"] == JUDGE_INPUT_MAX_CHARS
    assert by_phase["strategy"]["visible_chars"] == 0


def test_small_output_fits_and_missing_phases_are_absent():
    output = {"classify": {"domain": "Confused"}}

    window = build_judge_window(output)

    assert window["truncated"] is False
    assert window["cut_in_phase"] is None
    assert window["fully_visible_phases"] == ["classify"]
    assert window["absent_phases"] == [p for p in REAL_CASE_PHASES if p != "classify"]
    assert window["post_truncation_chars"] == window["pre_truncation_chars"] == len(_judge_slice(output))


def test_extra_judge_view_keys_are_reported_in_serialized_order():
    output = _output({"classify": 10, "strategy": 10})
    output["ingestion_metadata"] = {}

    window = build_judge_window(output)

    assert [item["phase"] for item in window["phases"] if item["status"] != PHASE_ABSENT] == [
        "classify",
        "strategy",
        "ingestion_metadata",
    ]


def test_format_names_every_phase_status():
    output = _output({"classify": 1_000, "hypotheses": OVERFLOWING_PHASE_CHARS, "strategy": 5_000})
    line = format_judge_window(build_judge_window(output))

    assert "classify=full" in line
    assert "hypotheses=partial(" in line
    assert "strategy=excluded" in line
    assert "gauntlet=absent" in line
    assert format_judge_window({}) == "unavailable"


def test_build_judge_window_never_raises(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("broken")

    monkeypatch.setattr(eval_runner.judge_window_view, "describe_judge_window", boom)

    window = build_judge_window({"classify": {"domain": "Complex"}})

    assert window["status"] == "unavailable"


def test_judge_window_does_not_change_pass_fail_or_summary():
    base = CaseResult(
        case_id="G01",
        domain_match=True,
        hypothesis_count_ok=True,
        frameworks_covered=1.0,
        must_mention_hits=1.0,
        data_labeling_correct=True,
        judge_overall=80,
    )
    truncated_window = build_judge_window(_output({"classify": JUDGE_INPUT_MAX_CHARS + 14_000}))
    assert truncated_window["truncated"] is True
    with_window = CaseResult(**{**asdict(base), "judge_window": truncated_window})

    assert pass_fail(base) == pass_fail(with_window) is True
    plain = summarize_results([base], threshold=0.75, mode="real", case_ids=["G01"])
    windowed = summarize_results([with_window], threshold=0.75, mode="real", case_ids=["G01"])
    for key in ("passed", "total", "pass_rate", "ok", "aggregate_failure_kind"):
        assert plain[key] == windowed[key]


def test_mock_run_saves_every_case_output_and_its_window(tmp_path, monkeypatch):
    async def unexpected_judge(*args, **kwargs):
        pytest.fail("mock mode must not call the judge")

    monkeypatch.setattr(eval_runner, "judge_case", unexpected_judge)
    report_dir = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["run_evals", "--mock", "--report", str(report_dir)])

    asyncio.run(eval_runner.main())

    summary = json.loads((report_dir / "summary.json").read_text())
    cases = load_cases()
    assert summary["total"] == len(cases)
    for case in cases:
        saved = json.loads(case_output_path(report_dir, case["id"]).read_text())
        assert saved["classify"]["domain"] == case["expected_domain"]
    for case_summary in summary["cases"]:
        assert case_summary["judge_window"]["status"] == STATUS_COMPUTED
        assert case_summary["judge_window"]["fully_visible_phases"][0] == "classify"


def _write_shard(path, results, *, gate="gate_a_anthropic_primary", outputs=None):
    summary = summarize_results(
        results, threshold=0.75, mode="real", case_ids=[r.case_id for r in results], provider_gate=gate
    )
    write_summary(path, summary)
    for case_id, output in (outputs or {}).items():
        eval_runner.write_case_output(path, case_id, output)


def test_aggregate_collects_outputs_only_from_accepted_shards(tmp_path):
    cases = load_cases()
    ids = [case["id"] for case in cases]
    half = len(ids) // 2
    shard_a, shard_b, shard_other_gate = tmp_path / "a", tmp_path / "b", tmp_path / "other"
    _write_shard(
        shard_a,
        [CaseResult(case_id=i) for i in ids[:half]],
        outputs={i: {"classify": {"domain": f"from-a-{i}"}} for i in ids[:half]},
    )
    # Shard b reports its cases but one output is missing.
    _write_shard(
        shard_b,
        [CaseResult(case_id=i) for i in ids[half:]],
        outputs={i: {"classify": {"domain": f"from-b-{i}"}} for i in ids[half + 1:]},
    )
    # A shard from another gate is refused by aggregation, so its outputs are not copied.
    _write_shard(
        shard_other_gate,
        [CaseResult(case_id=ids[0])],
        gate="gate_b_openai_fallback",
        outputs={ids[0]: {"classify": {"domain": "from-other-gate"}}},
    )
    dirs = [str(shard_other_gate), str(shard_a), str(shard_b)]
    out_dir = tmp_path / "agg"

    summary = aggregate_summaries(dirs, threshold=0.75, expect_gate="gate_a_anthropic_primary")
    collected = collect_case_outputs(
        dirs, out_dir, case_ids=summary["case_ids"], expect_gate="gate_a_anthropic_primary"
    )

    assert collected["missing"] == [ids[half]]
    assert collected["copied"] == [i for i in ids if i != ids[half]]
    first = json.loads(case_output_path(out_dir, ids[0]).read_text())
    assert first["classify"]["domain"] == f"from-a-{ids[0]}"
    assert not case_output_path(out_dir, ids[half]).exists()


def test_a_failed_case_leaves_no_earlier_output_in_a_reused_report_dir(tmp_path, monkeypatch):
    case_id = load_cases()[0]["id"]
    report_dir = tmp_path / "out"
    eval_runner.write_case_output(report_dir, case_id, {"classify": {"domain": "from an earlier run"}})

    async def fail(case):
        raise RuntimeError("case failed before producing output")

    monkeypatch.setattr(eval_runner, "run_case_mock", fail)
    monkeypatch.setattr(sys, "argv", ["run_evals", "--mock", "--cases", case_id, "--report", str(report_dir)])

    with pytest.raises(SystemExit):
        asyncio.run(eval_runner.main())

    summary = json.loads((report_dir / "summary.json").read_text())
    assert summary["cases"][0]["errors"] == ["case failed before producing output"]
    assert not case_output_path(report_dir, case_id).exists()


def test_aggregate_drops_an_earlier_aggregate_output_for_a_case_now_missing(tmp_path):
    ids = [case["id"] for case in load_cases()]
    shard = tmp_path / "shard"
    _write_shard(
        shard,
        [CaseResult(case_id=i) for i in ids],
        outputs={i: {"classify": {"domain": "current"}} for i in ids[1:]},
    )
    out_dir = tmp_path / "agg"
    eval_runner.write_case_output(out_dir, ids[0], {"classify": {"domain": "from an earlier aggregate"}})

    collected = collect_case_outputs([str(shard)], out_dir, case_ids=ids)

    assert collected["missing"] == [ids[0]]
    assert not case_output_path(out_dir, ids[0]).exists()


def test_aggregate_into_a_shard_dir_keeps_that_shard_outputs(tmp_path):
    ids = [case["id"] for case in load_cases()]
    shard = tmp_path / "shard"
    _write_shard(
        shard,
        [CaseResult(case_id=i) for i in ids],
        outputs={i: {"classify": {"domain": "current"}} for i in ids},
    )

    collected = collect_case_outputs([str(shard)], shard, case_ids=ids)

    assert collected["missing"] == []
    assert json.loads(case_output_path(shard, ids[0]).read_text())["classify"]["domain"] == "current"


def test_aggregate_reported_into_a_shard_dir_still_collects_the_other_shards(tmp_path, monkeypatch):
    ids = [case["id"] for case in load_cases()]
    half = len(ids) // 2
    shard_a, shard_b = tmp_path / "a", tmp_path / "b"
    _write_shard(
        shard_a,
        [CaseResult(case_id=i) for i in ids[:half]],
        outputs={i: {"classify": {"domain": f"from-a-{i}"}} for i in ids[:half]},
    )
    _write_shard(
        shard_b,
        [CaseResult(case_id=i) for i in ids[half:]],
        outputs={i: {"classify": {"domain": f"from-b-{i}"}} for i in ids[half + 1:]},
    )
    # Left in shard a by an earlier run, for a case shard b reports without an output.
    eval_runner.write_case_output(shard_a, ids[half], {"classify": {"domain": "stale"}})
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_evals", "--aggregate", str(shard_a), str(shard_b), "--report", str(shard_a)],
    )

    try:
        asyncio.run(eval_runner.main())
    except SystemExit:
        pass

    assert json.loads((shard_a / "summary.json").read_text())["total"] == len(ids)
    for i in ids[:half]:
        assert json.loads(case_output_path(shard_a, i).read_text())["classify"]["domain"] == f"from-a-{i}"
    for i in ids[half + 1:]:
        assert json.loads(case_output_path(shard_a, i).read_text())["classify"]["domain"] == f"from-b-{i}"
    assert not case_output_path(shard_a, ids[half]).exists()


def test_case_output_path_cannot_escape_the_report_dir(tmp_path):
    path = case_output_path(tmp_path, "../../etc/passwd")

    assert path.parent == tmp_path / "cases"
