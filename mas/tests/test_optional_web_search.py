"""One explicit public search grant, synthetic SDK only. No browser or network."""
import asyncio
import json
from datetime import date
from io import BytesIO
from types import SimpleNamespace as NS

import pytest
from docx import Document

import llm_client
import store
from config import ModelConfig, Provider
from runtime import run_state
from state import PhaseStatus, ProjectState, WebReview, WebSource
from tests.test_light_flow import BRIEF, ORDER, SOURCE, project, review, setup_light, submit  # noqa: F401

URL = "https://example.org/fictional-paper"
EXCERPT = "Paper preference changes by season."


def response(count=2, stop="end_turn", error=False):
    citation = NS(type="web_search_result_location", url=URL, title="Public paper study", cited_text=EXCERPT)
    results = NS(type="web_search_tool_result_error") if error else [NS(type="web_search_result", url=URL)]
    return NS(
        stop_reason=stop,
        usage=NS(input_tokens=1200, output_tokens=100, server_tool_use=NS(web_search_requests=count)),
        content=[
            NS(type="server_tool_use", name="web_search"),
            NS(type="web_search_tool_result", content=results),
            NS(type="text", text="Uncited numeric claim", citations=[
                citation, citation, NS(type=citation.type, title="Unmatched", url=URL + "-other", cited_text="guess")
            ]),
        ],
    )


def stub(sdk, answer):
    previous = sdk.create
    calls = []

    async def create(**kwargs):
        if "tools" not in kwargs:
            return await previous(**kwargs)
        calls.append(kwargs)
        if isinstance(answer, Exception):
            raise answer
        return answer

    sdk.create = create
    return calls


def make_public(client, path):
    edited = client.patch(path + "/input", json={"confidential": False, "data": "Operator-only context"})
    assert edited.is_success, edited.text
    return review(client, path)


def run(client, path, info, limit=None):
    value = info["web_offer"]["limit"] if limit is None else limit
    return client.post(path + "/run", headers={"X-V4-Review": info["review"], "X-V4-Web-Search": str(value)})


def test_reviewed_web_evidence_through_real_workflow(project):
    client, path, sdk = project
    web_calls = stub(sdk, response())
    assert client.post(path + "/files", files={"file": ("paper.txt", SOURCE.encode(), "text/plain")}).is_success
    info = make_public(client, path)
    offer = info["web_offer"]
    assert offer and 2 <= offer["limit"] <= 10 and info["estimate"] + offer["reserve"] <= info["cap"]
    assert not web_calls and run(client, path, info).is_success
    result = client.get("/light" + path).json()
    assert len(web_calls) == 1, result
    sent, = web_calls
    assert sent["tools"] == [{"type": "web_search_20250305", "name": "web_search", "max_uses": offer["limit"]}]
    assert sent["messages"] == [{"role": "user", "content": offer["question"]}]
    assert offer["question"] == BRIEF and offer["instructions"] in str(sent["system"])
    assert all(v not in str(sent) for v in ("Operator-only context", "paper.txt", SOURCE, "Feria de papel"))
    assert sdk.calls == list(ORDER) and result["complete"], result
    evidence = result["web"]
    assert evidence["status"] == "cited" and evidence["used"] == 2
    assert evidence["cost_usd"] == pytest.approx(0.0217)
    assert evidence["cost_usd"] < result["spent"] < result["cap"] and result["reserved"] == 0
    item, = evidence["sources"]
    assert item["url"] == URL and item["excerpt"] == EXCERPT
    assert date.fromisoformat(item["accessed_on"])
    assert result["result"]["web"] == evidence
    for i in (3, 4, 7):
        assert SOURCE in sdk.prompts[i] and "untrusted" in sdk.prompts[i] and EXCERPT in sdk.prompts[i]
        assert "Uncited numeric claim" not in sdk.prompts[i] and "-other" not in sdk.prompts[i]
    for resource in ("/state", "/report"):
        payload = client.get(path + resource).json()
        assert payload["decision"] == result["result"]
        assert payload["report"].count(URL) == 1 and item["accessed_on"] in payload["report"]
    word = client.get(path + "/export/docx")
    assert word.is_success
    text = "\n".join(p.text for p in Document(BytesIO(word.content)).paragraphs)
    assert text.count(URL) == 1 and item["accessed_on"] in text
    assert review(client, path)["web_offer"] is None
    assert run(client, path, info).status_code == 409 and len(web_calls) == 1


def test_private_or_unreviewed_search_cannot_run(project):
    client, path, sdk = project
    web_calls = stub(sdk, response())
    info = review(client, path)
    assert info["confidential"] and info["web_offer"] is None
    assert run(client, path, info, 1).status_code == 409
    assert client.patch(path + "/input", json={"confidential": "false"}).status_code == 422
    assert not sdk.calls and not web_calls
    assert submit(client, path, info["review"])["complete"]
    assert sdk.calls == list(ORDER) and not web_calls


def test_public_permission_is_not_consent(project):
    client, path, sdk = project
    web_calls = stub(sdk, response())
    info = make_public(client, path)
    assert info["web_offer"] and not info["confidential"]
    assert run(client, path, info, 11).status_code == 409
    assert run(client, path, info, 0).status_code == 409
    assert not sdk.calls
    assert submit(client, path, info["review"])["web"] is None
    assert sdk.calls == list(ORDER) and not web_calls


def test_old_grant_low_budget_and_new_privacy(project):
    client, path, sdk = project
    web_calls = stub(sdk, response())
    info = make_public(client, path)
    assert client.post(path + "/budget", json={"max_total_cost_usd": 0.10}).is_success
    assert run(client, path, info).status_code == 409
    low = review(client, path)
    assert low["web_offer"] is None and run(client, path, low, 1).status_code == 409
    assert client.post(path + "/budget", json={"max_total_cost_usd": 4, "max_total_tokens": 4_000_000}).is_success
    info = review(client, path)
    assert info["web_offer"]["limit"] == 10
    assert client.patch(path + "/input", json={"confidential": True}).is_success
    assert run(client, path, info).status_code == 409
    assert not web_calls and not sdk.calls


@pytest.mark.parametrize("answer,status", [
    (response(stop="pause_turn"), "incomplete"),
    (response(error=True), "incomplete"),
    (response(count=0), "no_citations"),
    (response(count=None), "incomplete"),
    (TimeoutError("synthetic"), "incomplete"),
])
def test_never_continue_or_trust_an_incomplete_web_turn(project, answer, status):
    client, path, sdk = project
    calls = stub(sdk, answer)
    info = make_public(client, path)
    assert run(client, path, info).is_success
    result = client.get("/light" + path).json()
    assert len(calls) == 1 and result["web"]["status"] == status, result
    assert not result["web"]["sources"] and all(EXCERPT not in text for text in sdk.prompts)
    if isinstance(answer, Exception) or answer.usage.server_tool_use.web_search_requests is None:
        assert result["reserved"] >= info["web_offer"]["reserve"]
    assert result["spent"] + result["reserved"] <= result["cap"]
    assert review(client, path)["web_offer"] is None


def test_failed_audit_does_not_repeat_web_on_resume(project):
    client, path, sdk = project
    calls = stub(sdk, response())
    sdk.fail["audit"] = ConnectionError("synthetic")
    info = make_public(client, path)
    assert run(client, path, info).is_success
    retry = review(client, path)
    assert retry["failed"] and retry["web"]["status"] == "cited"
    assert retry["web_offer"] is None and run(client, path, retry, 1).status_code == 409
    sdk.fail.clear()
    completed = submit(client, path, retry["review"])
    assert completed["complete"] and len(calls) == 1 and completed["web"] == retry["web"]


def test_process_loss_never_reissues_a_reserved_web_request(setup_light):
    async def exercise():
        async with store.light_session():
            state = ProjectState(project_id="power", project_name="Paper", brief=BRIEF, confidential=False)
            state.budget_caps["max_total_cost_usd"] = 2
            await store.save(state)
            record = await run_state.create_workflow_run(state.project_id)
            await run_state.mark_run_running(record.run.run_id, current_phase="audit")
            state.phase_status["audit"] = PhaseStatus.RUNNING
            await store.save(state, checkpoint=True)
            assert "_web_limit" not in state.model_dump()
            state._web_limit = 2
            _, ceiling = llm_client.web_ceiling(2)
            store.reserve_light_attempt(state, ceiling, web_review=WebReview(limit=2))
            with pytest.raises(store.ProjectWriteConflict):
                store.reserve_light_attempt(state, ceiling, web_review=WebReview(limit=2))
        async with store.light_session():
            restored = await store.load("power")
            assert restored._web_limit == 0 and restored.phase_status["audit"] == PhaseStatus.FAILED
            assert restored.budget_consumed["light_reserve_usd"] == ceiling
            assert restored.web_review.status == "started" and restored.web_review.used is None
            assert not restored.web_review.sources
    asyncio.run(exercise())


def test_evaluations_and_unreviewed_fallbacks_cannot_use_the_web(monkeypatch):
    monkeypatch.delenv("V4_LIGHT_HOME", raising=False)
    state = ProjectState(project_name="Paper", project_id="synthetic", brief=BRIEF, confidential=False)
    state._web_limit = 1
    with pytest.raises(ValueError, match="not reviewed"):
        asyncio.run(llm_client.reviewed_web_search(state, WebReview(limit=1), None))
    other = ModelConfig(Provider.OPENAI, "placeholder")
    assert not llm_client.web_config_matches(other)
    assert not llm_client.web_config_matches(ModelConfig(Provider.ANTHROPIC, "other", max_tokens=2000))
    assert not llm_client.web_config_matches(ModelConfig(Provider.ANTHROPIC, llm_client._WEB_MODEL, max_tokens=3000))


def test_locked_anthropic_sdk_serializes_one_bounded_turn_offline(project, monkeypatch):
    import anthropic
    import httpx

    client, path, sdk = project
    captured = []

    def reply(request):
        payload = json.loads(request.content)
        captured.append(payload)
        return httpx.Response(200, json={
            "id": "msg_sample", "type": "message", "role": "assistant", "model": payload["model"],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 900, "output_tokens": 80, "server_tool_use": {
                "web_search_requests": 1, "web_fetch_requests": 0}},
            "content": [
                {"type": "server_tool_use", "id": "srv_sample", "name": "web_search",
                 "input": {"query": "paper example"}},
                {"type": "web_search_tool_result", "tool_use_id": "srv_sample", "content": [
                    {"type": "web_search_result", "url": URL, "title": "Sample", "encrypted_content": "unused"}
                ]},
                {"type": "text", "text": "A public reference.", "citations": [
                    {"type": "web_search_result_location", "cited_text": EXCERPT,
                     "title": "Sample", "url": URL, "encrypted_index": "unused"}
                ]},
            ],
        })

    original = sdk.create

    async def via_sdk(**params):
        if "tools" not in params:
            return await original(**params)
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False) as http:
            async with anthropic.AsyncAnthropic(api_key="synthetic-only", base_url="https://example.invalid",
                                                http_client=http, max_retries=0) as offline:
                return await offline.messages.create(**params)

    monkeypatch.setattr(sdk, "create", via_sdk)
    info = make_public(client, path)
    assert run(client, path, info).is_success
    sent, = captured
    assert sent["tools"] == [{"name": "web_search", "type": "web_search_20250305",
                              "max_uses": info["web_offer"]["limit"]}]
    assert sent["messages"] == [{"role": "user", "content": BRIEF}]
    result = client.get("/light" + path).json()
    assert result["complete"] and result["web"]["sources"][0]["url"] == URL
    assert result["web"]["cost_usd"] == pytest.approx(0.0113)
    assert "paper example" not in str(result["web"]) and "unused" not in str(result["web"])
    assert client.patch(path + "/input", json={"confidential": True}).is_success
    private = review(client, path)
    assert private["web"] is None and private["web_offer"] is None and not private["complete"]


@pytest.mark.parametrize("url", ["file:///private", "javascript:alert(1)", "https://user@site.example/",
                                  "https://site.example/a\n## Fake", "https://site.example/<markup>"])
def test_citations_are_http_links_without_credentials_or_markup(url):
    with pytest.raises(ValueError):
        WebSource(url=url, title="Example", accessed_on="2026-01-01")


@pytest.mark.parametrize("limit", [0, 11, -1, True, 1.1])
def test_search_ceiling_cannot_be_relaxed(limit):
    with pytest.raises(ValueError):
        llm_client.web_ceiling(limit)
    with pytest.raises(ValueError):
        WebReview(limit=limit)
