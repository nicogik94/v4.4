"""The Cynefin domain rules of the classify prompt.

The domain is decided by the causal nature of the system, not by whether the
alternatives are enumerated: an outcome that turns on how adaptive agents respond
is Complex, and a loss under way whose cause is unknown is Chaotic. The rules are
written in general terms, so they must not borrow distinctive words from the
golden or holdout briefs they are measured against.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from orchestrator import ProjectState, build_classify_prompt

EVALS_DIR = Path(__file__).resolve().parents[1] / "evals"
CASE_FILES = ("golden_cases.jsonl", "classify_holdout_cases.jsonl", "classify_holdout_2_cases.jsonl")

# Words the rules may share with a brief: function words and the one noun the
# rules cannot avoid. Anything else shared with a brief is a sign that a rule was
# written for a case; reword the rule rather than extend this list.
SHARED_WORDS_ALLOWED = {
    "decision",
    "does",
    "from",
    "that",
    "their",
    "this",
    "through",
    "what",
    "whose",
    "will",
    "with",
}


def domain_rules() -> str:
    prompt = build_classify_prompt(ProjectState(project_id="domain-rules", brief=""))
    start = prompt.index("Cynefin domain rules")
    end = prompt.index("Return `domain` as exactly one of")
    return prompt[start:end]


def words(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z][a-z'-]+", text.lower()) if len(word) >= 4}


def briefs() -> dict[str, str]:
    found: dict[str, str] = {}
    for name in CASE_FILES:
        for line in (EVALS_DIR / name).read_text(encoding="utf-8").splitlines():
            if line.strip():
                case = json.loads(line)
                found[case["id"]] = case["brief"]
    return found


def test_domain_follows_causal_nature_not_enumerated_alternatives():
    rules = domain_rules()

    assert "causal nature of the system" in rules
    assert "enumerated list of alternatives does not settle the domain" in rules
    assert "This holds even when the alternatives are enumerated" in rules


def test_adaptive_agents_make_a_decision_complex():
    complex_rule = domain_rules().split("- Complex:")[1].split("- Chaotic:")[0]

    for agent in (
        "counterparty",
        "platform or rule-setter changing the terms",
        "competitor whose action or expected answer is part of the situation",
    ):
        assert agent in complex_rule
    assert "agents that adapt" in complex_rule
    # An agent changing the terms counts even when it is not answering the
    # decision-maker: the terms themselves are still moving.
    assert "by reshaping on their own the terms the organization operates under" in complex_rule


def test_complex_needs_agents_the_brief_shows():
    complex_rule = domain_rules().split("- Complex:")[1].split("- Chaotic:")[0]

    assert "the brief shows these agents, by name or through an action of theirs that is under way" in complex_rule
    assert "Do not supply such agents when none appears in the brief" in complex_rule
    assert "purchase behavior of buyers" in complex_rule


def test_complicated_keeps_measurable_conditions_and_fixed_players():
    complicated_rule = domain_rules().split("- Complicated:")[1].split("- Complex:")[0]

    assert "how buyers or users respond in aggregate under terms that are stable" in complicated_rule
    assert "fixed condition rather than agents expected to answer" in complicated_rule
    assert "Uncertainty in an estimate does not by itself make a decision Complex" in complicated_rule


def test_chaotic_is_loss_under_way_with_unknown_cause_stabilize_first():
    chaotic_rule = domain_rules().split("- Chaotic:")[1].split("- Confused:")[0]

    assert "Check for Chaotic before the remaining domains" in domain_rules()
    assert "under way and keeps accruing" in chaotic_rule
    assert "sharp, unexplained fall" in chaotic_rule
    assert "cause is not yet understood" in chaotic_rule
    assert "stabilize" in chaotic_rule and "before diagnosing" in chaotic_rule
    assert "gradual deterioration that can be analyzed before acting" in chaotic_rule
    assert "deadline with no ongoing loss" in chaotic_rule


def test_rules_no_longer_list_decision_topics():
    rules = domain_rules().lower()

    for topic in ("pricing", "channel", "market-entry", "offer-positioning", "method-validation", "ship/fix/delay"):
        assert topic not in rules


def test_rules_share_no_distinctive_word_with_any_case_brief():
    rule_words = words(domain_rules())

    shared = {
        case_id: sorted((words(brief) & rule_words) - SHARED_WORDS_ALLOWED)
        for case_id, brief in briefs().items()
    }

    assert {case_id: found for case_id, found in shared.items() if found} == {}
