from __future__ import annotations

import os
from unittest.mock import patch

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["BOOTSTRAP_ADMIN_EMAIL"] = "admin@example.com"
os.environ["BOOTSTRAP_ADMIN_PASSWORD"] = "test-password-long-enough"
os.environ["JWT_SECRET_KEY"] = "test-jwt-secret-key-at-least-thirty-two-characters"
os.environ["WA_ACCESS_TOKEN"] = "test-token"
os.environ["WA_PHONE_NUMBER_ID"] = "123456789"
os.environ["WA_API_VERSION"] = "v23.0"
os.environ["META_APP_SECRET"] = "test-meta-app-secret"
os.environ["WEBHOOK_VERIFY_TOKEN"] = "test-webhook-verify-token"

import pytest
from fastapi.testclient import TestClient

from backend.database import Base, engine
from backend.main import app


@pytest.fixture
def client():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    rate_limiter = patch("backend.main.enforce_email_rate_limit")
    rate_limiter.start()
    with TestClient(app) as test_client:
        try:
            yield test_client
        finally:
            rate_limiter.stop()
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def auth_headers(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/auth/login",
        json={"email": "admin@example.com", "password": "test-password-long-enough"},
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}
