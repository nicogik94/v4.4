"""Exercise the real eight-step path up to the SDK, strictly with invented data."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import api
import llm_client
import store
from runtime import run_state
from tests.test_workflow_runner import make_completed_state, make_monitor_payload, make_strategy_payload


ORIGIN = "http://127.0.0.1:8765"
BRIEF = "¿Conviene fabricar veinte cuadernos azules o verdes para la feria de papel?"
SOURCE = "Dieciséis reservas azules y cuatro verdes. Última nota del documento."
EXPECTED = "Prueba los cuadernos azules en una tirada pequeña."
ORDER = ("classify", "hypotheses", "gauntlet", "audit", "strategy", "sqi", "monitor", "report")


class SyntheticAnthropic:
    """Replace only the SDK. Keep governance, routing, parsing and checkpoints active."""

    def __init__(self):
        self.messages = self
        self.calls = []
        self.prompts = []
        self.fail = {}
        self.bad = set()
        self.wait = 0
        self.observer = None
        fixture = make_completed_state().model_dump(mode="json")
        self.outputs = {phase: fixture[phase] for phase in ORDER}
        self.outputs["audit"]["top_findings"] = ["Las reservas pueden cancelarse."]
        strategy = make_strategy_payload()
        strategy["executive_strategy"] = EXPECTED
        strategy["strategies"][0].update(
            action="Imprime dos muestras.", justification="Hay dieciséis reservas.",
            risk_if_ignored="Podrían cancelarse las reservas.",
        )
        self.outputs["strategy"] = strategy
        self.outputs["monitor"] = make_monitor_payload()
        self.outputs["report"] = (
            "# Decisión\nElegir un color.\n# Recomendación\n" + EXPECTED +
            " [Evidence: knowledge_abcdef123456 | example#1] (SQI 80/100)"
            "\n# Por qué se recomienda\nDieciséis de veinte reservas son azules. (Brier 0.2)\n"
            "# Desconocidos / no proporcionados\nNo sabemos cuántas compras se concretarán.\n"
            "# Siguientes acciones\nImprime dos muestras y comprueba el color.\n"
            "# Umbrales para cambiar de curso\nCambia si quedan menos de diez reservas.\n"
            "# Apéndice: Análisis técnico\nDQ SQI Brier preflight."
        )

    async def create(self, **params):
        prompt = params["messages"][0]["content"]
        names = ("PHASE 0:", "PHASE 1:", "Run a 10-framework", "PHASE 2:", "PHASE 3:",
                 "STRATEGY QUALITY", "PHASE 4:", "PHASE 5:")
        phase = next((name for text, name in zip(names, ORDER) if prompt.startswith(text)), "unexpected")
        self.calls.append(phase)
        self.prompts.append(prompt)
        assert "cache_control" not in params["system"][0]
        if self.observer:
            self.observer(phase)
        if self.wait:
            await asyncio.sleep(self.wait)
        if phase in self.fail:
            raise self.fail[phase]
        output = self.outputs[phase]
        text = output if isinstance(output, str) else json.dumps(output)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="not JSON" if phase in self.bad else text)],
            stop_reason="end_turn", usage=SimpleNamespace(input_tokens=120, output_tokens=180),
        )


@pytest.fixture
def setup_light(tmp_path, monkeypatch):
    monkeypatch.setenv("V4_LIGHT_HOME", str(tmp_path / "store"))
    monkeypatch.setattr(store, "DATABASE_URL", "")
    monkeypatch.setattr(llm_client, "ANTHROPIC_API_KEY", "synthetic-only")
    monkeypatch.setattr(llm_client, "OPENAI_API_KEY", "")
    monkeypatch.setattr(llm_client, "_breaker", llm_client.CircuitBreaker())
    monkeypatch.setattr(llm_client, "_semantic_cache", None)
    sdk = SyntheticAnthropic()
    monkeypatch.setattr(llm_client, "_get_anthropic", lambda: sdk)
    monkeypatch.setattr(llm_client, "_get_openai", Mock(side_effect=AssertionError))
    server = SimpleNamespace(origin=ORIGIN, should_exit=False, alternate=False)
    monkeypatch.setattr(api.app.state, "light", server, raising=False)
    return sdk


@pytest.fixture
def project(setup_light):
    with TestClient(api.app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        created = client.post("/projects", json={
            "name": "Feria de papel", "brief": BRIEF,
            "output_language": "es-MX", "report_mode": "decision_memo_pilot_plan",
        })
        assert created.status_code == 200, created.text
        yield client, "/projects/" + created.json()["project_id"], setup_light


def review(client, path):
    response = client.get("/light" + path + "?review=true")
    assert response.status_code == 200, response.text
    return response.json()


def submit(client, path, token):
    response = client.post(path + "/run", headers={"X-V4-Review": token})
    assert response.status_code == 200, response.text
    return client.get("/light" + path).json()


def test_preview_then_eight_steps_and_exports(project):
    client, path, sdk = project
    assert client.get(path + "/export/pdf").status_code == 409
    cycle = client.post(path + "/clarifications/cycles").json()
    answer = {"question_id": cycle["open_questions"][0]["question_id"], "answer_text": "Antes del viernes."}
    assert client.post(path + "/clarifications/answers", json=answer).status_code == 200
    assert client.post(path + "/files", files={"file": ("paper.txt", SOURCE.encode(), "text/plain")}).is_success
    data = review(client, path)
    assert data["cap"] == 2 and data["spent"] == 0 and 0 < data["estimate"] < 2
    assert data["brief"] == BRIEF and data["answers"][0]["text"] == answer["answer_text"]
    assert SOURCE in data["sources"][0]["parts"][0]
    assert not data["sensitive"] and not sdk.calls
    completed = submit(client, path, data["review"])
    assert sdk.calls == list(ORDER), (sdk.calls, completed, client.get(path + "/state").json()["phase_failure_details"])
    assert completed["complete"] and completed["done"] == 8
    assert completed["spent"] > 0 and completed["reserved"] == 0
    assert completed["result"]["recommendation"] == EXPECTED
    assert completed["result"]["why"] == "Dieciséis de veinte reservas son azules."
    assert "diez" in completed["result"]["change"] and "cancelarse" in completed["result"]["risks"]
    assert "muestras" in completed["result"]["next"] and "Brier" not in str(completed["result"])
    assert SOURCE in sdk.prompts[3] and SOURCE in sdk.prompts[4] and SOURCE in sdk.prompts[7]
    for fmt, magic in [("pdf", b"%PDF"), ("docx", b"PK")]:
        response = client.get(path + "/export/" + fmt)
        assert response.status_code == 200 and response.content.startswith(magic)
    assert client.post(path + "/files", files={"file": ("more.txt", b"More paper.", "text/plain")}).is_success
    assert not client.get("/light" + path).json()["complete"]
    assert client.get(path + "/export/docx").status_code == 409
    assert submit(client, path, review(client, path)["review"])["complete"]
    assert sdk.calls == list(ORDER) + list(ORDER[3:])


def test_stale_or_missing_review_cannot_launch(project):
    client, path, sdk = project
    assert client.post(path + "/phase", json={"phase": "classify"}).status_code == 409
    assert client.post(path + "/run").status_code == 409
    for suffix, update in [("/budget", {"max_total_cost_usd": 1.5}),
                           ("/risk-classification", {"classification": "limited_risk", "rationale": "test"})]:
        token = review(client, path)["review"]
        assert client.post(path + suffix, json=update).is_success
        assert client.post(path + "/run", headers={"X-V4-Review": token}).status_code == 409
    token = review(client, path)["review"]
    assert client.patch(path + "/input", json={"brief": "¿Qué cartón comprar?"}).is_success
    assert client.post(path + "/run", headers={"X-V4-Review": token}).status_code == 409
    assert not sdk.calls


@pytest.mark.parametrize("topic", ["empleo", "crédito", "seguros", "educación"])
def test_sensitive_topic_requires_an_explicit_choice(project, topic):
    client, path, sdk = project
    assert client.patch(path + "/input", json={"brief": "Decisión sobre " + topic}).is_success
    preview = review(client, path)
    assert preview["sensitive"]
    assert client.post(path + "/run", headers={"X-V4-Review": preview["review"]}).status_code == 409
    assert not sdk.calls
    assert client.post(path + "/risk-classification", json={"classification": "prohibited", "rationale": "test"}).is_success
    preview = review(client, path)
    assert preview["blocked"]
    assert client.post(path + "/run", headers={"X-V4-Review": preview["review"], "X-V4-Risk": "prohibited"}).status_code == 409
    assert not sdk.calls


def test_budget_blocks_before_dispatch_and_does_not_reuse_approval(project):
    client, path, sdk = project
    assert client.post(path + "/budget", json={"max_total_cost_usd": 0}).status_code == 400
    assert client.post(path + "/budget", json={"max_total_cost_usd": 0.01}).is_success
    token = review(client, path)["review"]
    result = submit(client, path, token)
    assert not sdk.calls and not result["complete"] and result["spent"] == 0
    assert "tope" in result["message"]
    assert client.post(path + "/run", headers={"X-V4-Review": token}).status_code == 409


def test_retry_from_first_unfinished_step_only(project):
    client, path, sdk = project
    sdk.bad.add("audit")
    report = submit(client, path, review(client, path)["review"])
    assert report["failed"] and report["done"] == 3
    assert sdk.calls[:4] == list(ORDER[:4])
    before = len(sdk.calls)
    sdk.bad.clear()
    result = submit(client, path, review(client, path)["review"])
    assert result["complete"]
    assert sdk.calls[before:] == list(ORDER[3:])


@pytest.mark.parametrize("error, message", [
    (type("Rejected", (Exception,), {"status_code": 401})("not a real key"), "clave"),
    (type("OverQuota", (Exception,), {"status_code": 400})("Your credit balance is too low"), "saldo"),
    (ConnectionError("offline"), "Internet"),
])
def test_provider_errors_are_actionable_and_keep_the_draft(project, error, message):
    client, path, sdk = project
    sdk.fail["classify"] = error
    completed = submit(client, path, review(client, path)["review"])
    assert completed["failed"] and message in completed["message"], completed
    assert client.get(path + "/state").json()["brief"] == BRIEF
    assert not completed["result"] and client.get(path + "/export/pdf").status_code == 409


def test_hold_survives_a_power_loss(setup_light):
    async def exercise():
        from state import ProjectState, PhaseStatus

        async with store.light_session():
            state = ProjectState(project_id="synthetic", project_name="Paper", brief=BRIEF)
            state.budget_caps["max_total_cost_usd"] = 2
            await store.save(state)
            record = await run_state.create_workflow_run(state.project_id)
            await run_state.mark_run_running(record.run.run_id, current_phase="audit")
            state.phase_status["audit"] = PhaseStatus.RUNNING
            await store.save(state, checkpoint=True)
            store.reserve_light_attempt(state, 0.35)
        async with store.light_session():
            state = await store.load("synthetic")
            assert state.budget_consumed["light_reserve_usd"] == 0.35
            assert state.budget_consumed["total_cost_usd"] == 0
            assert state.phase_status["audit"] == PhaseStatus.FAILED
    asyncio.run(exercise())


def test_newer_review_document_answer_and_credential_each_revoke_the_receipt(project, monkeypatch):
    client, path, sdk = project

    def denied(token):
        response = client.post(path + "/run", headers={"X-V4-Review": token})
        assert response.status_code == 409
        assert not sdk.calls

    stale = review(client, path)["review"]
    token = review(client, path)["review"]
    denied(stale)
    assert client.post(path + "/files", files={"file": ("blue.txt", b"Blue", "text/plain")}).is_success
    denied(token)
    cycle = client.post(path + "/clarifications/cycles").json()
    answer = {"question_id": cycle["open_questions"][0]["question_id"], "answer_text": "Un mes."}
    token = review(client, path)["review"]
    assert client.post(path + "/clarifications/answers", json=answer).is_success
    denied(token)
    token = review(client, path)["review"]
    monkeypatch.setattr(api.app.state.light, "vault", Mock(), raising=False)
    monkeypatch.setattr(llm_client, "reset_provider_clients", Mock())
    assert client.post("/light/key", headers={"content-type": "text/plain"}, content="invented-new-value").is_success
    denied(token)


def make_pdf(pages):
    from io import BytesIO
    from PIL import Image
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen.canvas import Canvas

    stream = BytesIO()
    writer = Canvas(stream)
    for text in pages:
        if text is None:
            writer.drawImage(ImageReader(Image.new("RGB", (20, 20), "blue")), 40, 50, 120, 120)
        else:
            writer.drawString(40, 200, text)
        writer.showPage()
    writer.save()
    return stream.getvalue()


def test_unreadable_pages_are_numbered_and_block_partial_dispatch(project):
    client, path, sdk = project
    scanned = make_pdf([None, None])
    response = client.post(path + "/files", files={"file": ("scan.pdf", scanned, "application/pdf")})
    assert response.status_code == 400
    assert response.json()["detail"]["read_issues"]["missing_pages"] == [1, 2]
    assert not client.get(path + "/files").json()["files"]
    mixed = make_pdf(["First", None, "Third", "", "Last"])
    response = client.post(path + "/files", files={"file": ("mixed.pdf", mixed, "application/pdf")})
    assert response.is_success, response.text
    file = client.get(path + "/files").json()["files"][0]
    assert file["parse_summary"]["read_issues"]["missing_pages"] == [2, 4]
    blocked = review(client, path)
    assert "mixed.pdf" in blocked["blocked"] and "Documentos" in blocked["blocked"]
    assert client.post(path + "/run", headers={"X-V4-Review": blocked["review"]}).status_code == 409
    assert not sdk.calls
    assert client.delete(path + "/files/" + file["file_id"]).is_success
    assert not review(client, path)["blocked"]
    assert client.get(path + "/state").json()["brief"] == BRIEF


def test_preserve_the_text_and_disclose_other_word_parts(project):
    from io import BytesIO
    from docx import Document

    client, path, sdk = project
    buffer = BytesIO()
    document = Document()
    document.sections[0].header.paragraphs[0].text = "Header outside body"
    document.add_paragraph("Paper memo")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "Last cell"
    document.save(buffer)
    resp = client.post(path + "/files", files={"file": ("notes.docx", buffer.getvalue())})
    assert resp.is_success, resp.text
    assert resp.json()["parse_summary"]["read_issues"]["outside_body"] == ["margins"]
    preview = review(client, path)
    assert "Last cell" in str(preview["sources"]) and "Header outside body" not in str(preview["sources"])
    assert not sdk.calls


def test_sheet_selection_is_explicit(project):
    from io import BytesIO
    from openpyxl import Workbook

    client, path, sdk = project
    stream = BytesIO()
    book = Workbook()
    book.active.title = "Paper"
    book.active.append(["Shade", "Units"])
    book.active.append(["Blue", 15])
    book.create_sheet("Cover").append(["Printer"])
    book.save(stream)
    response = client.post(path + "/files", files={"file": ("data.xlsx", stream.getvalue())})
    assert response.is_success, response.text
    summary = response.json()["parse_summary"]
    assert summary["sheet_name"] == "Paper" and summary["read_issues"]["other_sheets"] == ["Cover"]
    assert summary["row_count"] == 1 and not sdk.calls


@pytest.mark.parametrize("content", [b"x" * 5_000_001, b"a" * 160_001, b"broken \xff"],
                         ids=["byte-limit", "text-limit", "encoding"])
def test_rejected_input_leaves_the_saved_copy_untouched(project, content):
    client, path, sdk = project
    existing = {"file": ("paper.txt", SOURCE.encode(), "text/plain")}
    assert client.post(path + "/files", files=existing).is_success
    before = client.get(path + "/files").json()
    rejected = client.post(path + "/files", files={"file": ("too-big.txt", content, "text/plain")})
    assert rejected.status_code == 400
    assert client.get(path + "/files").json() == before
    assert SOURCE in str(review(client, path)["sources"]) and not sdk.calls


def test_exact_complete_document_limit_and_combined_overflow(project):
    client, path, sdk = project
    for name, marker in (("first.txt", b"AAA"), ("last.txt", b"ZZZ")):
        upload = {"file": (name, b"x" * 79_997 + marker, "text/plain")}
        result = client.post(path + "/files", files=upload)
        assert result.is_success
    preview = review(client, path)
    assert not preview["blocked"]
    assert "AAA" in str(preview["sources"]) and "ZZZ" in str(preview["sources"])
    extra = {"file": ("over.txt", b"1", "text/plain")}
    assert client.post(path + "/files", files=extra).is_success
    blocked = review(client, path)
    assert "160,000" in blocked["blocked"] and "varias decisiones" in blocked["blocked"]
    assert client.post(path + "/run", headers={"X-V4-Review": blocked["review"]}).status_code == 409
    assert len(client.get(path + "/files").json()["files"]) == 3
    assert not sdk.calls
