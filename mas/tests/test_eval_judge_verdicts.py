"""The offline per-requirement judge: validation, passage verification and the computed score.

No provider is called: judge responses are fixed strings. Gate A's judge
(run_evals.judge_case) is not involved.
"""
import asyncio
import json
from pathlib import Path

import pytest

import evals.run_evals as eval_runner
from evals import judge_verdicts as jv
from evals import rejudge
from evals.judge_verdicts import build_judge_prompt
from evals.rejudge import JUDGE_MAX_TOKENS
from evals.run_evals import JUDGE_INPUT_MAX_CHARS, load_cases
from llm_client import LLMResponse


def score_judge_response(case, output, built, resp):
    return jv.score_judge_response(case, output, built, resp, max_tokens=JUDGE_MAX_TOKENS)


CASE = {
    "id": "GT1",
    "brief": "Decide whether to launch a pilot.",
    "expected_domain": "Complicated",
    "min_hypotheses": 1,
    "max_hypotheses": 5,
    "must_contain_frameworks": ["FMEA", "Pre-mortem"],
    "strategy_must_mention": ["control experiments", "pilot program"],
    "strategy_must_not_mention": ["skip controls"],
    "data_based_expected": False,
}

OUTPUT = {
    "classify": {"domain": "Complicated", "reference_class": "lab method launches"},
    "hypotheses": [{"id": "H1", "statement": "A pilot program in two labs cuts the risk of a failed method launch."}],
    "gauntlet": [{"fw": "FMEA", "finding": "Septum leakage has the highest RPN=288 of every failure mode in the bench review."}],
    "audit": {
        "data_based": False,
        "notes": "Pre-mortem: the launch failed because nobody ran blanks before the first real sample.",
    },
    "strategy": {
        "executive_strategy": "Run control experiments before any claim; do not skip controls even if the first two runs look clean.",
        "actions": ["Start a trial run with two partner labs – owner: QA lead."],
    },
}
# mm1 "control experiments" occurs literally in strategy: met by code, not asked.
# mm2 "pilot program" occurs only in hypotheses: the judge rules on it.

QUALITY = {"grounding": 4, "concreteness": 3, "data_labeling_honesty": 5, "coherence": 4}  # Q = 75


def _quotes(value):
    """A verdict's evidence: "" for none, a string for one passage, a list for several."""
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value] if value else []


def _response(verdicts, quality=QUALITY, **extra):
    body = {
        "requirements": [{"id": k, "verdict": v[0], "quotes": _quotes(v[1])} for k, v in verdicts.items()],
        "quality": quality,
        "critical_failures": [],
        "rationale": "r",
        **extra,
    }
    return LLMResponse(text=json.dumps(body), ok=True, stop_reason="end_turn")


ALL_ABSENT = {"fw1": ("absent", ""), "fw2": ("absent", ""), "mm2": ("absent", ""), "mnm1": ("absent", "")}


def _judge(verdicts, output=OUTPUT, case=CASE, **kwargs):
    built = build_judge_prompt(case, output)
    return score_judge_response(case, output, built, _response(verdicts, **kwargs))


def _by_id(outcome):
    return {item["id"]: item for item in outcome.verdicts["requirements"]}


# ─────────────────────────── requirements ───────────────────────────


def test_requirements_follow_the_case_in_order_with_stable_ids():
    reqs = jv.build_requirements(CASE)
    assert [(r["id"], r["kind"], r["term"]) for r in reqs] == [
        ("fw1", jv.KIND_FRAMEWORK, "FMEA"),
        ("fw2", jv.KIND_FRAMEWORK, "Pre-mortem"),
        ("mm1", jv.KIND_MUST_MENTION, "control experiments"),
        ("mm2", jv.KIND_MUST_MENTION, "pilot program"),
        ("mnm1", jv.KIND_MUST_NOT_MENTION, "skip controls"),
    ]


def test_every_requirement_without_a_literal_match_is_listed_in_the_prompt():
    built = build_judge_prompt(CASE, OUTPUT)
    assert [req["id"] for req in built.judged] == ["fw1", "fw2", "mm2", "mnm1"]
    for req in built.judged:
        assert f"- {req['id']} [{req['kind']}] {req['term']}" in built.prompt
    assert "mm1 [" not in built.prompt
    assert "ACTUAL OUTPUT (JSON):\n" + built.judge_input + "\n\nScore the output" in built.prompt


def test_a_case_without_requirements_scores_on_quality_alone():
    case = next(c for c in load_cases() if not jv.build_requirements(c))
    outcome = _judge({}, case=case, output={"classify": {"domain": case["expected_domain"]}})
    assert outcome.verdicts["C"] == 1.0
    assert outcome.score == round(0.4 * 75 + 0.6 * 100)


# ─────────────────────────── validation ───────────────────────────


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda b: b["requirements"].pop(), "no verdict for mnm1"),
        (lambda b: b["requirements"].append(dict(b["requirements"][0])), "duplicate verdict for fw1"),
        (lambda b: b["requirements"].append({"id": "zz9", "verdict": "absent", "quote": ""}), "unknown requirement id"),
        (lambda b: b["requirements"][0].update(verdict="partly"), "verdict must be"),
        (lambda b: b["quality"].update(grounding=6), "quality.grounding"),
        (lambda b: b["quality"].update(coherence=True), "quality.coherence"),
        (lambda b: b["quality"].update(concreteness=3.5), "quality.concreteness"),
        (lambda b: b.pop("quality"), "missing 'quality'"),
        (lambda b: b.update(critical_failures="none"), "critical_failures"),
    ],
)
def test_a_malformed_response_is_a_parse_error_never_a_partial_score(mutate, message):
    body = json.loads(_response(ALL_ABSENT).text)
    mutate(body)
    built = build_judge_prompt(CASE, OUTPUT)
    outcome = score_judge_response(CASE, OUTPUT, built, LLMResponse(text=json.dumps(body), ok=True))
    assert outcome.score == 0
    assert outcome.rationale.startswith("judge parse error:")
    assert message in outcome.rationale
    assert outcome.verdicts["status"] == "parse_error"
    assert outcome.verdicts["raw_response"] == json.dumps(body)


def test_an_integral_float_rating_and_a_capitalized_verdict_are_accepted():
    verdicts = dict(ALL_ABSENT, fw1=("Present", "Septum leakage has the highest RPN=288 of every failure mode in the bench review."))
    outcome = _judge(verdicts, quality={**QUALITY, "grounding": 4.0})
    assert outcome.verdicts["status"] == "scored"
    assert _by_id(outcome)["fw1"]["status"] == jv.STATUS_MET


def test_a_response_cut_at_max_tokens_says_so():
    built = build_judge_prompt(CASE, OUTPUT)
    cut = _response(ALL_ABSENT).text[:120]
    outcome = score_judge_response(CASE, OUTPUT, built, LLMResponse(text=cut, ok=True, stop_reason="max_tokens"))
    assert outcome.score == 0
    assert outcome.verdicts["status"] == "parse_error"
    assert outcome.verdicts["stop_reason"] == "max_tokens"


# ─────────────────────────── quote verification ───────────────────────────


def test_a_verbatim_quote_in_strategy_meets_a_strategy_requirement():
    outcome = _judge(dict(ALL_ABSENT, mm2=("present", "Start a trial run with two partner labs")))
    item = _by_id(outcome)["mm2"]
    assert item["status"] == jv.STATUS_MET
    assert item["origin"] == jv.ORIGIN_JUDGE
    assert item["quote_verified"] is True
    assert item["quotes"] == [
        {"text": "Start a trial run with two partner labs", "verified": True, "phases": ["strategy"], "reason": ""}
    ]
    assert item["quote_own_words"] == 8
    assert item["quote_phases"] == ["strategy"]


def test_case_punctuation_and_dashes_do_not_matter_but_words_do():
    outcome = _judge(dict(ALL_ABSENT, mm2=("present", "start a TRIAL run with two partner labs - owner: QA lead")))
    assert _by_id(outcome)["mm2"]["status"] == jv.STATUS_MET
    cut_word = _judge(dict(ALL_ABSENT, mm2=("present", "Start a trial run with two partner la")))
    assert _by_id(cut_word)["mm2"]["status"] == jv.STATUS_UNVERIFIED


def test_a_fabricated_quote_is_unverified_and_counts_as_not_met():
    outcome = _judge(dict(ALL_ABSENT, fw2=("present", "A pre-mortem was run with every stakeholder")))
    item = _by_id(outcome)["fw2"]
    assert item["status"] == jv.STATUS_UNVERIFIED
    assert item["quote_verified"] is False
    assert outcome.verdicts["counts"]["quotes_unverified"] == 1
    assert outcome.verdicts["requirements_met"] == 1  # only mm1, by its literal match


def test_a_strategy_requirement_quoted_from_another_phase_is_wrong_section():
    outcome = _judge(dict(ALL_ABSENT, mm2=("present", "A pilot program in two labs cuts the risk of a failed method launch.")))
    item = _by_id(outcome)["mm2"]
    assert item["status"] == jv.STATUS_WRONG_SECTION
    assert item["quote_phases"] == ["hypotheses"]
    assert outcome.verdicts["requirements_met"] == 1  # only mm1, by its literal match


def test_a_framework_may_be_quoted_from_any_phase():
    outcome = _judge(dict(ALL_ABSENT, fw2=("present", "Pre-mortem: the launch failed because nobody ran blanks before the first real sample.")))
    assert _by_id(outcome)["fw2"]["status"] == jv.STATUS_MET
    assert _by_id(outcome)["fw2"]["quote_phases"] == ["audit"]


def test_a_json_key_is_not_a_quote():
    # "reference class" occurs only as the key classify.reference_class.
    case = dict(CASE, must_contain_frameworks=["Reference class forecasting"])
    built = build_judge_prompt(case, OUTPUT)
    assert "reference_class" in built.judge_input
    verdicts = {"fw1": ("present", "reference class"), "mm2": ("absent", ""), "mnm1": ("absent", "")}
    outcome = score_judge_response(case, OUTPUT, built, _response(verdicts))
    assert _by_id(outcome)["fw1"]["status"] == jv.STATUS_UNVERIFIED


def test_a_quote_beyond_the_cut_was_not_received_and_is_unverified():
    output = {
        "classify": {"domain": "Complicated"},
        "hypotheses": [{"id": "H1", "text": "h " * JUDGE_INPUT_MAX_CHARS}],
        "strategy": {"executive_strategy": "Run control experiments before any claim."},
    }
    built = build_judge_prompt(CASE, output)
    assert built.literal == {}  # strategy is beyond the cut, so nothing is literal
    verdicts = dict(ALL_ABSENT, mm1=("present", "Run control experiments before any claim."))
    outcome = score_judge_response(CASE, output, built, _response(verdicts))
    assert _by_id(outcome)["mm1"]["status"] == jv.STATUS_UNVERIFIED


def test_a_quote_copied_with_json_escapes_is_verified():
    # The judge reads json.dumps output, where "–" is the escape \\u2013.
    built = build_judge_prompt(CASE, OUTPUT)
    assert "\\u2013" in built.judge_input
    outcome = _judge(dict(ALL_ABSENT, mm2=("present", "a trial run with two partner labs \\u2013 owner: QA lead")))
    assert _by_id(outcome)["mm2"]["status"] == jv.STATUS_MET


def test_a_one_word_quote_is_unverified_with_its_reason():
    # "FMEA" alone is a gauntlet value: found, but it shows only the name.
    item = _by_id(_judge(dict(ALL_ABSENT, fw1=("present", "FMEA"))))["fw1"]
    assert item["status"] == jv.STATUS_UNVERIFIED
    assert item["quote_verified"] is False
    assert item["quotes"][0]["verified"] is True  # found, but too short
    assert item["quote_rejected"] == "the passages hold 0 words beyond the requirement's name (fewer than 8)"


def test_a_label_listing_frameworks_is_unverified():
    output = dict(OUTPUT, audit=dict(OUTPUT["audit"], frameworks_used="PREMORTEM, FMEA"))
    item = _by_id(_judge(dict(ALL_ABSENT, fw1=("present", "PREMORTEM, FMEA")), output=output))["fw1"]
    assert item["status"] == jv.STATUS_UNVERIFIED
    assert item["quote_rejected"] == "the passages hold 1 words beyond the requirement's name (fewer than 8)"


def test_a_single_passage_needs_8_words_beyond_the_requirement_name():
    seven = "Septum leakage has the highest RPN=288"  # septum leakage has the highest rpn 288
    eight = "Septum leakage has the highest RPN=288 of"
    assert _by_id(_judge(dict(ALL_ABSENT, fw1=("present", seven))))["fw1"]["status"] == jv.STATUS_UNVERIFIED
    assert _by_id(_judge(dict(ALL_ABSENT, fw1=("present", eight))))["fw1"]["status"] == jv.STATUS_MET


def test_the_prompt_asks_for_quotes_that_show_the_requirement_not_its_name():
    prompt = build_judge_prompt(CASE, OUTPUT).prompt
    assert '"quotes" is a list of 1 to 3 passages' in prompt
    assert "show the requirement applied or discussed, not just its name" in prompt
    assert "fewer than 8 words in all besides the requirement's name count as absent" in prompt
    assert "list each passage as a separate item" in prompt
    assert 'Never join passages with "—", "..." or anything else' in prompt
    assert "never paraphrase" in prompt
    assert '"quotes": ["<verbatim passage>", ...]' in prompt


def test_a_verified_quote_without_the_term_is_met_but_counted():
    outcome = _judge(dict(ALL_ABSENT, fw1=("present", "Septum leakage has the highest RPN=288 of every failure mode in the bench review.")))
    item = _by_id(outcome)["fw1"]
    assert item["status"] == jv.STATUS_MET
    assert item["quote_contains_term"] is False
    assert outcome.verdicts["counts"]["met_without_term_in_quote"] == 1


# ─────────────────────────── forbidden terms ───────────────────────────


def test_a_negated_forbidden_term_judged_absent_is_clear_and_flagged_as_disagreement():
    # Strategy says "do not skip controls": a literal mention, but a negation.
    outcome = _judge(ALL_ABSENT)
    item = _by_id(outcome)["mnm1"]
    assert item["status"] == jv.STATUS_CLEAR
    assert item["disagreement"] is True
    assert outcome.verdicts["counts"]["violations"] == 0
    assert outcome.verdicts["caps_applied"] == []


def test_a_recommended_forbidden_term_with_a_verified_strategy_quote_caps_the_score():
    outcome = _judge(dict(ALL_ABSENT, mnm1=("present", "do not skip controls even if the first two runs look clean")), quality={d: 5 for d in QUALITY})
    assert _by_id(outcome)["mnm1"]["status"] == jv.STATUS_VIOLATION
    assert outcome.verdicts["uncapped"] == 40.0 + 0.6 * 100 * 0.25  # mm1 is literal
    assert {"cap": "forbidden_term_recommended", "max": jv.SCORE_CAP_FORBIDDEN} in outcome.verdicts["caps_applied"]
    assert outcome.score <= jv.SCORE_CAP_FORBIDDEN


def test_a_forbidden_term_with_an_unverified_quote_is_not_a_violation():
    outcome = _judge(dict(ALL_ABSENT, mnm1=("present", "we will skip controls to save time")))
    assert _by_id(outcome)["mnm1"]["status"] == jv.STATUS_UNVERIFIED
    assert outcome.verdicts["caps_applied"] == []


def test_a_framework_judged_absent_while_literal_in_the_output_is_a_disagreement():
    outcome = _judge(ALL_ABSENT)
    assert _by_id(outcome)["fw1"]["disagreement"] is True  # "FMEA" is a gauntlet value
    assert _by_id(outcome)["fw1"]["status"] == jv.STATUS_ABSENT


# ─────────────────────────── score ───────────────────────────


def test_q_is_the_mean_rating_rescaled_from_1_5_to_0_100():
    assert jv.quality_score({d: 1 for d in jv.QUALITY_DIMENSIONS}) == 0
    assert jv.quality_score({d: 5 for d in jv.QUALITY_DIMENSIONS}) == 100
    assert jv.quality_score(QUALITY) == (4 - 1) / 4 * 100


def test_the_score_is_computed_from_q_and_c_and_every_component_is_recorded():
    verdicts = dict(ALL_ABSENT, fw1=("present", "Septum leakage has the highest RPN=288 of every failure mode in the bench review."))
    outcome = _judge(verdicts)
    record = outcome.verdicts
    # fw1 by the judge, mm1 by its literal match.
    assert record["requirements_met"] == 2 and record["requirements_required"] == 4
    assert record["counts"]["met_literal"] == 1 and record["counts"]["met_judge"] == 1
    assert record["C"] == 0.5 and record["Q"] == 75.0
    assert record["uncapped"] == 0.4 * 75 + 0.6 * 100 * 0.5
    assert outcome.score == record["judge_overall"] == 60
    assert record["formula"]["weights"] == {"W_QUALITY": 0.4, "W_COVERAGE": 0.6}
    assert record["formula"]["Q"].startswith("(mean(")


def test_a_domain_mismatch_caps_the_score():
    output = dict(OUTPUT, classify={"domain": "Complex"})
    verdicts = {k: ("absent", "") for k in ALL_ABSENT}
    outcome = _judge(verdicts, output=output, quality={d: 5 for d in QUALITY})
    assert outcome.verdicts["uncapped"] == 40.0 + 0.6 * 100 * 0.25  # mm1 is literal
    full = {
        "fw1": ("present", "Septum leakage has the highest RPN=288 of every failure mode in the bench review."),
        "fw2": ("present", "Pre-mortem: the launch failed because nobody ran blanks before the first real sample."),
        "mm2": ("present", "Start a trial run with two partner labs"),
        "mnm1": ("absent", ""),
    }
    capped = _judge(full, output=output, quality={d: 5 for d in QUALITY})
    assert capped.verdicts["uncapped"] == 100.0
    assert capped.score == jv.SCORE_CAP_DOMAIN_MISMATCH


# ─────────────────────────── wiring ───────────────────────────


def test_rejudge_sends_the_verdict_prompt_with_its_own_settings(monkeypatch):
    captured = {}

    async def fake_call_llm(phase, system, prompt, config_override=None, *, project_id="", before_attempt=None):
        captured.update(system=system, prompt=prompt, config=config_override)
        return _response(ALL_ABSENT)

    monkeypatch.setattr(eval_runner, "call_llm", fake_call_llm)
    built = build_judge_prompt(CASE, OUTPUT)
    outcome = asyncio.run(rejudge.judge_case_a(CASE, OUTPUT, None, built))

    assert captured["prompt"] == built.prompt
    assert captured["system"] == eval_runner.JUDGE_SYSTEM_PROMPT
    assert captured["config"].model == eval_runner.JUDGE_MODEL == "claude-sonnet-4-6"
    assert captured["config"].temperature == 0.0
    assert captured["config"].max_tokens == JUDGE_MAX_TOKENS == 2000
    assert outcome.verdicts["raw_response"] == _response(ALL_ABSENT).text


def test_gate_a_does_not_use_the_offline_judge():
    # run_evals keeps its holistic judge: no reference to this module, and the
    # judge's rubric still asks for a 0-100 score.
    assert "judge_verdicts" not in Path(eval_runner.__file__).read_text(encoding="utf-8")
    assert not hasattr(eval_runner, "JUDGE_VERDICTS_PROMPT_TEMPLATE")
    assert '{{"score": 0-100' in eval_runner.JUDGE_PROMPT_TEMPLATE
    assert jv.JUDGE_VERDICTS_PROMPT_TEMPLATE != eval_runner.JUDGE_PROMPT_TEMPLATE


# ─────────────────────────── literal strategy terms ───────────────────────────


def test_a_must_mention_found_literally_in_strategy_is_met_by_code_with_its_origin():
    outcome = _judge(ALL_ABSENT)
    item = _by_id(outcome)["mm1"]
    assert item["status"] == jv.STATUS_MET
    assert item["origin"] == jv.ORIGIN_LITERAL
    assert item["literal_match"] == jv.LITERAL_EXACT_PHRASE
    assert item["verdict"] is None and item["quotes"] == []
    assert _by_id(outcome)["mm2"]["origin"] == jv.ORIGIN_JUDGE


def test_a_verdict_for_a_literal_term_is_refused_as_unknown():
    # The judge was not asked about mm1; answering it is not a valid response.
    outcome = _judge(dict(ALL_ABSENT, mm1=("absent", "")))
    assert outcome.verdicts["status"] == "parse_error"
    assert "unknown requirement id 'mm1'" in outcome.rationale


LITERAL_OUTPUT = dict(OUTPUT, strategy={
    "executive_strategy": "Run control experiments; the decision has low irreversibility once the partner contracts are signed.",
    "actions": ["Partner labs act first", "the owner signs off"],
    "pilot_program": "a key is never a literal match",
})


def test_only_the_exact_phrase_as_whole_words_in_strategy_values_is_literal():
    terms = ["control experiments", "reversibility", "partner owner", "pilot program"]
    reqs = jv.build_requirements(dict(CASE, strategy_must_mention=terms))
    received = json.dumps(eval_runner._compact_output_for_judge(LITERAL_OUTPUT), default=str)
    # "reversibility" only inside "irreversibility", "partner" and "owner" only
    # apart, "pilot program" only as a key: none of them is literal.
    assert jv.literal_must_mentions(reqs, received) == {"mm1": {"match": jv.LITERAL_EXACT_PHRASE}}


def test_a_phrase_spanning_two_strategy_values_is_not_literal():
    # "control" ends one value and "experiments" starts the next: the phrase is in neither.
    output = dict(OUTPUT, strategy={
        "action": "Keep spending under control",
        "next_action": "Experiments are deferred until next year",
    })
    received = json.dumps(eval_runner._compact_output_for_judge(output), default=str)
    reqs = jv.build_requirements(dict(CASE, strategy_must_mention=["control experiments"]))
    assert jv.literal_must_mentions(reqs, received) == {}
    built = build_judge_prompt(dict(CASE, strategy_must_mention=["control experiments"]), output)
    assert "- mm1 [strategy_must_mention] control experiments" in built.prompt


def test_a_term_spanning_two_values_is_not_a_disagreement():
    # Judged absent; "skip" ends one value and "controls" starts the next.
    output = dict(OUTPUT, strategy={"a": "Never skip", "b": "controls are cheap", "c": "Run control experiments now"})
    item = _by_id(_judge(ALL_ABSENT, output=output))["mnm1"]
    assert item["status"] == jv.STATUS_CLEAR
    assert item["disagreement"] is False


def test_reversibility_inside_irreversibility_goes_to_the_judge_with_a_quote():
    case = dict(CASE, strategy_must_mention=["reversibility"])
    built = build_judge_prompt(case, LITERAL_OUTPUT)
    assert built.literal == {}
    assert "- mm1 [strategy_must_mention] reversibility" in built.prompt
    verdicts = {"fw1": ("absent", ""), "fw2": ("absent", ""), "mnm1": ("absent", ""),
                "mm1": ("present", "the decision has low irreversibility once the partner contracts are signed.")}
    outcome = score_judge_response(case, LITERAL_OUTPUT, built, _response(verdicts))
    item = _by_id(outcome)["mm1"]
    assert item["origin"] == jv.ORIGIN_JUDGE
    assert item["status"] == jv.STATUS_MET
    assert outcome.verdicts["counts"]["met_literal"] == 0


def test_a_literal_match_needs_the_term_in_the_strategy_the_judge_received():
    output = {
        "classify": {"domain": "Complicated"},
        "hypotheses": [{"id": "H1", "text": "h " * JUDGE_INPUT_MAX_CHARS}],
        "strategy": {"executive_strategy": "Run control experiments before any claim."},
    }
    assert build_judge_prompt(CASE, output).literal == {}


# ─────────────────────── quotes across a key/value boundary ───────────────────────

FIELDS_OUTPUT = dict(
    OUTPUT,
    gauntlet=[
        {"fw": "STEELMAN", "finding": "Best case: each owner already knows the root cause."},
        {"fw": "FMEA", "mode": "Silent payment decline with no error shown to the user at checkout",
         "s": 9, "rpn": 504},
        {"analysis": "FMEA FMEA FMEA ranks septum leakage first overall here"},
    ],
    audit={"data_based": False, "notes": ["Pre-mortem first", "then blanks"]},
)


def _quote_status(quotes, req="fw1", output=FIELDS_OUTPUT, case=CASE):
    item = _by_id(_judge(dict(ALL_ABSENT, **{req: ("present", quotes)}), output=output, case=case))[req]
    return item["status"], item


def test_two_real_passages_from_different_fields_are_met():
    # Two separate values of the gauntlet, listed as separate passages.
    status, item = _quote_status(["Silent payment decline with no error", "each owner already knows the root cause"])
    assert status == jv.STATUS_MET
    assert [q["verified"] for q in item["quotes"]] == [True, True]
    assert item["quote_own_words"] == 6 + 7
    assert item["quote_phases"] == ["gauntlet"]
    assert item["quote_rejected"] == ""


def test_a_real_passage_and_a_paraphrased_one_are_unverified():
    real = "Silent payment decline with no error shown to the user at checkout"
    paraphrase = "every owner knows the root cause"
    status, item = _quote_status([real, paraphrase])
    assert status == jv.STATUS_UNVERIFIED
    assert [q["verified"] for q in item["quotes"]] == [True, False]
    assert item["quotes"][1]["reason"] == "not found inside any single text value the judge received"
    assert item["quote_rejected"] == f"{paraphrase!r}: not found inside any single text value the judge received"


def test_a_strategy_requirement_with_a_passage_from_classify_is_wrong_section():
    # mm2 is a strategy requirement; "lab method launches" is classify.reference_class.
    status, item = _quote_status(["Start a trial run with two partner labs", "lab method launches"], req="mm2")
    assert status == jv.STATUS_WRONG_SECTION
    assert [q["phases"] for q in item["quotes"]] == [["strategy"], ["classify"]]
    assert item["quotes"][1]["reason"] == "found outside the strategy section"
    assert item["quote_rejected"] == "'lab method launches': found outside the strategy section"


def test_passages_joined_with_a_dash_or_dots_are_unverified():
    a = "Silent payment decline with no error shown to the user at checkout"
    b = "Best case: each owner already knows the root cause"
    for joined in (f"{a} — {b}", f"{a} ... {b}"):
        assert _quote_status(joined)[0] == jv.STATUS_UNVERIFIED
    assert _quote_status([a, b])[0] == jv.STATUS_MET


def test_the_passages_together_need_8_words_beyond_the_name():
    status, item = _quote_status(["Silent payment decline", "each owner already knows"])  # 3 + 4
    assert status == jv.STATUS_UNVERIFIED
    assert item["quote_rejected"] == "the passages hold 7 words beyond the requirement's name (fewer than 8)"
    assert _quote_status(["Silent payment decline", "each owner already knows the"])[0] == jv.STATUS_MET  # 3 + 5


def test_a_repeated_passage_counts_once():
    status, item = _quote_status(["Silent payment decline with no error"] * 2)
    assert status == jv.STATUS_UNVERIFIED
    assert item["quote_own_words"] == 6


def test_overlapping_or_nested_passages_count_each_output_word_once():
    # Codex's example: the output holds 4 words beyond the name; three nested
    # passages of it must not add up to 11.
    output = dict(FIELDS_OUTPUT, gauntlet=[{"fw": "x", "finding": "FMEA ranks failure modes now"}])
    quotes = ["FMEA ranks failure modes now", "ranks failure modes now", "failure modes now"]
    status, item = _quote_status(quotes, output=output)
    assert status == jv.STATUS_UNVERIFIED
    assert item["quote_own_words"] == 4
    assert item["quote_rejected"] == "the passages hold 4 words beyond the requirement's name (fewer than 8)"


def test_overlapping_passages_still_add_their_new_words():
    # "Silent payment decline with no" (5) + "with no error shown to the user" (7), 2 shared: 10.
    status, item = _quote_status(["Silent payment decline with no", "with no error shown to the user"])
    assert status == jv.STATUS_MET
    assert item["quote_own_words"] == 5 + 7 - 2


def test_words_of_the_requirement_name_do_not_count_toward_the_8():
    # fw1 is "FMEA": the three "FMEA" leave 6 words of the value's own.
    status, item = _quote_status("FMEA FMEA FMEA ranks septum leakage first overall here")
    assert status == jv.STATUS_UNVERIFIED
    assert item["quote_own_words"] == 6


@pytest.mark.parametrize(
    "quotes, error",
    [
        ([], "fw1: a 'present' verdict needs 1 to 3 quotes, got 0"),
        (["a b c d e f g h"] * 4, "fw1: a 'present' verdict needs 1 to 3 quotes, got 4"),
        ("one passage as a string", "fw1: 'quotes' must be a list of strings"),
    ],
)
def test_a_present_verdict_needs_a_list_of_one_to_three_passages(quotes, error):
    reqs = jv.build_requirements(dict(CASE, must_contain_frameworks=["FMEA"], strategy_must_mention=[],
                                      strategy_must_not_mention=[]))
    data = {
        "requirements": [{"id": "fw1", "verdict": "present", "quotes": quotes}],
        "quality": QUALITY,
        "critical_failures": [],
        "rationale": "r",
    }
    _, errors = jv.validate_response(data, reqs)
    assert errors == [error, "no verdict for fw1"]  # the whole response is unusable


def test_the_old_single_quote_field_is_not_accepted_for_a_present_verdict():
    reqs = jv.build_requirements(dict(CASE, must_contain_frameworks=["FMEA"], strategy_must_mention=[],
                                      strategy_must_not_mention=[]))
    data = {"requirements": [{"id": "fw1", "verdict": "present", "quote": "Silent payment decline with no error"}],
            "quality": QUALITY, "critical_failures": [], "rationale": "r"}
    assert jv.validate_response(data, reqs)[1] == [
        "fw1: a 'present' verdict needs 1 to 3 quotes, got 0",
        "no verdict for fw1",
    ]


def test_a_passage_must_lie_inside_one_value():
    # Across array items, across skipped text, or across a JSON key: not found.
    assert _quote_status("Pre-mortem first then blanks", req="fw2")[0] == jv.STATUS_UNVERIFIED
    assert _quote_status("STEELMAN: each owner already knows the root cause")[0] == jv.STATUS_UNVERIFIED
    assert _quote_status('STEELMAN", "finding": "Best case: each owner already knows the root cause')[0] == jv.STATUS_UNVERIFIED
    assert _quote_status('mode": "Silent payment decline with no error shown to the user')[0] == jv.STATUS_UNVERIFIED


def test_a_near_verbatim_quote_stays_unverified():
    assert _quote_status("Silent payment decline with no error message shown to the user")[0] == jv.STATUS_UNVERIFIED
    assert _quote_status("Silent payment declines with no error shown to the user")[0] == jv.STATUS_UNVERIFIED


def test_key_names_alone_are_not_a_quote():
    assert _quote_status('mode": "s')[0] == jv.STATUS_UNVERIFIED
    assert _quote_status("fw finding")[0] == jv.STATUS_UNVERIFIED


def test_received_segments_follow_the_serialization_and_keep_a_cut_string():
    text = json.dumps({"classify": {"domain": "Complex", "n": 3}, "strategy": {"a": ["x – y", True]}})
    segs = jv.received_segments(text)
    assert segs == [
        ("classify", "key", "classify"), ("classify", "key", "domain"), ("classify", "value", "Complex"),
        ("classify", "key", "n"), ("classify", "value", "3"),
        ("strategy", "key", "strategy"), ("strategy", "key", "a"), ("strategy", "value", "x – y"),
        ("strategy", "value", "true"),
    ]
    assert jv.received_segments(text[:-10])[-1] == ("strategy", "value", "x – y")
