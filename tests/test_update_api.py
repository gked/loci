"""The /api/update endpoints."""

import pytest
from fastapi.testclient import TestClient

from loci import http_server
from loci.tools import update_check as uc


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "config.yml"))
    monkeypatch.delenv("LOCI_UPDATE_CHECK", raising=False)
    return TestClient(http_server.app, base_url="http://127.0.0.1:8000")


def test_status_reads_without_a_token(client):
    body = client.get("/api/update").json()
    assert body["update_check"] is True and body["auto_update"] is False


def test_changing_a_setting_needs_the_token(client):
    refused = client.post("/api/update", json={"auto_update": True})
    assert refused.status_code in (401, 403)
    assert uc.get_settings()["auto_update"] is False
