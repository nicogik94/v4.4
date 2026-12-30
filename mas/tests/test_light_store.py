"""Storage contract for the single-user Windows launcher. No provider or DB service."""
import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import api
import prediction_ledger as ledger
import store
from knowledge import files
from orchestrator import get_first_unfinished_phase
from runtime import run_state as runs
from state import ClassifyOutput, PhaseStatus, ProjectState
from tests.test_prediction_ledger import TODAY, _state


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "light store ñ"
    monkeypatch.setenv("V4_LIGHT_HOME", str(path))
    monkeypatch.setattr(store, "DATABASE_URL", "")
    return path


def project():
    return ProjectState(project_id="sample-42", project_name="Papel", brief="¿Qué tirada elegir?")


def test_file_and_project_share_one_commit(home):
    async def exercise():
        content = b"Sample 1200 cards.\nFinal note: 47 boxes."
        async with store.light_session():
            state = project()
            await store.save(state)
            with patch.object(files, "_store_upload_bytes", side_effect=AssertionError):
                uploaded = files.ingest_uploaded_file(
                    state, filename="notes.txt", media_type="text/plain", content=content, actor="operator"
                )
            assert "_pending_uploads" not in state.model_dump()
            state._pending_uploads[uploaded.manifest.file_id] = b"corrupt"
            with pytest.raises(store.ProjectWriteConflict):
                await store.save(state)
            assert not files.list_uploaded_files(await store.load(state.project_id))
            state._pending_uploads[uploaded.manifest.file_id] = content
            await store.save(state)
            assert not state._pending_uploads
        async with store.light_session():
            restored, = await store.list_all()
            assert restored.brief == state.brief
            assert files.list_uploaded_files(restored) == [uploaded.manifest]
            with store.light_db() as db:
                assert db.execute("SELECT content FROM files").fetchone()[0] == content
            files.delete_uploaded_file(restored, uploaded.manifest.file_id)
            await store.save(restored)
            with store.light_db() as db:
                assert db.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0

    asyncio.run(exercise())


def test_concurrent_edits_and_operator_controls(home):
    async def exercise():
        async with store.light_session():
            state = project()
            await store.save(state)
            one = await store.load(state.project_id)
            two = await store.load(state.project_id)
            async with store.edit_operator_controls(state.project_id) as edited:
                edited.kill_switch_active = True
            await store.refresh_operator_controls(one)
            assert one.kill_switch_active
            one.brief = "New request"
            await store.save(one)
            with pytest.raises(store.ProjectWriteConflict):
                await store.save(two)
            assert (await store.load(state.project_id)).brief == one.brief
            assert await store.delete(state.project_id)
            with pytest.raises(store.ProjectWriteConflict):
                await store.save(one)
            assert await store.load(state.project_id) is None

    asyncio.run(exercise())


def test_exclusive_startup_and_interrupted_worker_recovery(home):
    async def exercise():
        async with store.light_session():
            state = project()
            await store.save(state)
            first = await runs.create_workflow_run(state.project_id)
            assert first.durable and first.created
            assert not (await runs.create_workflow_run(state.project_id)).created
            posture = await runs.get_run_state_posture()
            assert posture["workflow_run_tracking"] == "durable_sqlite"
            assert posture["active_run_count"] == 1
            await runs.mark_run_running(first.run.run_id, current_phase="hypotheses")
            state.classify = ClassifyOutput(domain="synthetic")
            state.phase_status["classify"] = PhaseStatus.COMPLETED
            state.current_phase = "hypotheses"
            state.phase_status["hypotheses"] = PhaseStatus.RUNNING
            await store.save(state, checkpoint=True)
            with pytest.raises(store.ProjectStoreUnavailable):
                async with store.light_session():
                    pytest.fail("Second process acquired an active workspace")
            assert await runs.has_active_project_run(state.project_id)
        async with store.light_session():
            prior = await runs.get_workflow_run(first.run.run_id)
            assert prior.status == "failed" and prior.finished_at and "shutdown" in prior.error_summary
            assert not await runs.has_active_project_run(state.project_id)
            recovered = await store.load(state.project_id)
            assert recovered.phase_status["classify"] == PhaseStatus.COMPLETED
            assert recovered.phase_status["hypotheses"] == PhaseStatus.FAILED
            assert get_first_unfinished_phase(recovered) == "hypotheses"
            async with runs.workflow_owner(first.run.run_id, state.project_id):
                with pytest.raises(runs.WorkflowRunStateError):
                    await store.save(recovered)
            second = await runs.create_workflow_run(state.project_id)
            assert second.created and second.run.run_id != first.run.run_id
            assert await runs.mark_run_succeeded(second.run.run_id)
            assert await runs.mark_run_phase(first.run.run_id, "audit") is None
        async with store.light_session():
            assert (await runs.get_workflow_run(second.run.run_id)).status == "succeeded"
            await store.delete(state.project_id)
            assert await runs.get_workflow_run(first.run.run_id) is None
    asyncio.run(exercise())


def test_predictions_round_trip_resolution_and_withdrawal(home):
    async def exercise():
        state = _state()
        async with store.light_session():
            await store.save(state)
            ledger.apply_prediction_ledger(state, today=TODAY)
            assert (await ledger.sync_predictions(state))["backend"] == "sqlite"
            rows = await ledger.list_predictions(state.project_id, today=TODAY)
            assert len(rows) == 3
            await ledger.resolve_prediction(state.project_id, rows[0]["id"], realized=True, today=TODAY)
        async with store.light_session():
            current = await ledger.list_predictions(state.project_id, status="resolved", today=TODAY)
            assert [r["id"] for r in current] == [rows[0]["id"]]
            assert current[0]["realized"]
            assert len(await ledger.expire_overdue_predictions(today=date(2100, 1, 1), dry_run=True)) == 2
            await ledger.withdraw_predictions(state, reason="revision")
        async with store.light_session():
            assert len(await ledger.list_predictions(state.project_id, status="superseded")) == 2
            await store.delete(state.project_id)
            assert not await ledger.list_predictions(state.project_id)
    asyncio.run(exercise())


def test_backup_rotation_and_restore(home):
    async def exercise():
        async with store.light_session():
            state = project()
            await store.save(state)
        directory = home / "backups"
        other = directory / "notes.sqlite3"
        other.write_bytes(b"unrelated")
        today = date.today()
        for i in range(1, 11):
            (directory / f"v4-{today - timedelta(days=i)}.sqlite3").write_bytes(b"prior")
        async with store.light_session():
            state = await store.load(state.project_id)
            state.brief = "Latest version"
            await store.save(state)
        assert other.read_bytes() == b"unrelated"
        assert {f.name for f in directory.glob("v4-*.sqlite3")} == {
            f"v4-{today - timedelta(days=i)}.sqlite3" for i in range(7)
        }
        with closing(sqlite3.connect(directory / f"v4-{today}.sqlite3")) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert json.loads(db.execute("SELECT snapshot FROM projects").fetchone()[0])["brief"] == state.brief
    asyncio.run(exercise())


def test_postgres_priority_and_no_transient_fallback(home, monkeypatch):
    monkeypatch.setattr(store, "DATABASE_URL", "postgresql://unused.invalid/test")
    assert store.light_home() is None
    monkeypatch.setattr(store, "DATABASE_URL", "")
    with pytest.raises(store.ProjectStoreUnavailable):
        asyncio.run(store.save(project()))
    assert not home.exists()


def test_restart_with_http_client(home, monkeypatch):
    url_base = "http://127.0.0.1:8765"
    server = SimpleNamespace(origin=url_base, should_exit=False)
    monkeypatch.setattr(api.app.state, "light", server, raising=False)
    settings = {"base_url": url_base, "headers": {"Origin": url_base}}
    with TestClient(api.app, **settings) as browser:
        created = browser.post("/projects", json={"name": "Bosque", "brief": "¿Qué turno usar?"})
        assert created.status_code == 200, created.text
        url = "/projects/" + created.json()["project_id"]
        reply = browser.post(url + "/files", files={"file": ("color.txt", b"green paper", "text/plain")})
        assert reply.status_code == 200, reply.text
    with TestClient(api.app, **settings) as browser:
        saved = browser.get(url + "/state").json()
        assert saved["brief"] == "¿Qué turno usar?"
        assert saved["knowledge_layer"]["uploaded_files"][0]["filename"] == "color.txt"
        assert "_pending_uploads" not in saved
