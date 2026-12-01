from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import reload_settings
from app.database.bootstrap import init_database
from app.database.session import reset_database_engine
from app.main import create_app
from app.services.manual_gemini_service import set_manual_ai_provider_override


@pytest.fixture()
def test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "spotloc_manual_test.db"
    monkeypatch.setenv("SPOTLOC_ENV", "test")
    monkeypatch.setenv("SPOTLOC_MANUAL_MODE", "true")
    monkeypatch.setenv("FREE_REEL_LIMIT", "20")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    monkeypatch.setenv("SPOTLOC_SECRET_KEY", "manual-launch-test-secret-key-at-least-48-bytes-long-abc")
    monkeypatch.setenv("SPOTLOC_ADMIN_EMAILS", "admin@spotloc.app")
    reload_settings()
    reset_database_engine(f"sqlite:///{db_path}")
    init_database()
    yield db_path
    set_manual_ai_provider_override(None)


@pytest.fixture()
def client(test_env) -> TestClient:
    app = create_app()
    with TestClient(app) as c:
        yield c


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def register_user(client: TestClient, email: str, password: str = "StrongPass1234!", ip: str = "10.0.0.1") -> dict[str, Any]:
    resp = client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "device_name": "Manual Test", "platform": "android"},
        headers={"X-Forwarded-For": ip},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()
