from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # ``db.database_path`` reads the environment at call time, so pointing it
    # at a per-test file is enough to isolate each test.
    monkeypatch.setenv("LEDGER_DB_PATH", str(tmp_path / "ledger.db"))
    with TestClient(app) as test_client:
        yield test_client
