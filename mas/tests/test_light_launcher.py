"""The launcher must not trust another site, a port's occupant, or inherited keys."""
from ctypes import wintypes
import os
from pathlib import Path
import runpy
from types import SimpleNamespace
import uuid
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import api
import llm_client
import store


ORIGIN = "http://127.0.0.1:8765"
ROOT = Path(__file__).resolve().parents[2]
launcher = runpy.run_path(str(ROOT / "scripts" / "start_light.pyw"))


@pytest.fixture
def light(tmp_path, monkeypatch):
    monkeypatch.setenv("V4_LIGHT_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(store, "DATABASE_URL", "")
    monkeypatch.setattr(llm_client, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(llm_client, "reset_provider_clients", Mock())
    server = SimpleNamespace(origin=ORIGIN, alternate=True, should_exit=False, vault=Mock())
    monkeypatch.setattr(api.app.state, "light", server, raising=False)
    with TestClient(api.app, base_url=ORIGIN) as browser:
        yield browser, server


def test_same_origin_and_no_external_assets(light):
    browser, server = light
    for path in ("/", "/light.js", "/light.css", "/advanced", "/light/status"):
        response = browser.get(path, headers={"Origin": ORIGIN})
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == ORIGIN
        assert response.headers["cache-control"] == "no-store"
        assert "connect-src 'self'" in response.headers["content-security-policy"]
    assert "Vista sencilla" in browser.get("/advanced").text
    assert "Vista avanzada" in browser.get("/").text
    assert browser.get("/light/status").json() == {"configured": False, "alternate": True}


@pytest.mark.parametrize("headers", [
    {"Host": "localhost:8765"}, {"Host": "127.0.0.1:4444"}, {"Host": "other.invalid"},
    {"Origin": "null"}, {"Origin": "http://127.0.0.1:8766"}, {"Origin": "https://other.invalid"},
    {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
    [("Origin", ORIGIN), ("Origin", ORIGIN)],
    [("Host", "127.0.0.1:8765"), ("Host", "other.invalid")],
])
def test_reject_wrong_hosts_and_origins(light, headers):
    browser, server = light
    assert browser.get("/projects", headers=headers).status_code == 403
    assert browser.options("/", headers=headers).status_code == 403
    assert browser.post("/light/close", headers=headers).status_code == 403
    assert not server.should_exit


def test_write_requires_origin_and_shutdown_blocks_new_work(light):
    browser, server = light
    assert browser.post("/projects", json={}).status_code == 403
    assert browser.post("/light/close", headers={"Origin": ORIGIN}).status_code == 200
    assert server.should_exit
    assert browser.post("/projects", json={}, headers={"Origin": ORIGIN}).status_code == 409


def test_never_echo_or_log_a_credential(light, caplog):
    browser, server = light
    headers = {"Origin": ORIGIN, "Content-Type": "text/plain"}
    synthetic = "synthetic-only-" + uuid.uuid4().hex
    for payload, code in [(synthetic + "\n", 400), (synthetic * 22, 413)]:
        result = browser.post("/light/key", content=payload, headers=headers)
        assert result.status_code == code and synthetic not in result.text
    server.vault.write.assert_not_called()
    server.vault.write.side_effect = OSError(synthetic)
    result = browser.post("/light/key", content=synthetic, headers=headers)
    assert result.status_code == 503 and synthetic not in result.text
    assert not browser.get("/light/status").json()["configured"]
    server.vault.write.side_effect = None
    result = browser.post("/light/key", content=synthetic, headers=headers)
    assert result.status_code == 200 and synthetic not in result.text
    server.vault.write.assert_called_with(synthetic)
    assert llm_client.ANTHROPIC_API_KEY == synthetic
    llm_client.reset_provider_clients.assert_called_once()
    status = browser.get("/light/status")
    assert status.json()["configured"] and synthetic not in status.text
    assert synthetic not in caplog.text
    with store.light_db() as db:
        assert synthetic not in "\n".join(db.iterdump())


def test_occupied_port_is_never_opened():
    with launcher["bind"](0) as existing:
        existing.listen()
        occupied = existing.getsockname()[1]
        with launcher["bind"](occupied) as alternate:
            host, port = alternate.getsockname()
            assert host == "127.0.0.1" and port and port != occupied


@pytest.mark.skipif(os.name != "nt", reason="Native Windows event")
def test_double_click_wakes_only_this_copy(tmp_path):
    first = launcher["Reopen"](tmp_path)
    second = launcher["Reopen"](tmp_path)
    try:
        assert not first.running and second.running
        second.request()
        assert first.pending() and not first.pending()
    finally:
        second.close()
        first.close()


@pytest.mark.skipif(os.name != "nt", reason="Native Windows Credential Manager")
def test_vault_round_trip_under_a_unique_test_name():
    # Never read, write or delete the application's own credential.
    vault = launcher["Vault"]("V4/SyntheticTest/" + uuid.uuid4().hex)
    assert vault.read() == ""
    delete = vault.lib.CredDeleteW
    delete.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    delete.restype = wintypes.BOOL
    synthetic = "not-a-provider-key-" + uuid.uuid4().hex
    vault.write(synthetic)
    try:
        assert vault.read() == synthetic
    finally:
        assert delete(vault.target, 1, 0)
    assert vault.read() == ""
