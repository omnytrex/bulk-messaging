from __future__ import annotations

import json
from io import BytesIO
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

from backend.email_service import EmailConfigurationError, send_verification_email


def test_verification_email_uses_resend_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SENDGRID_API_KEY", raising=False)
    monkeypatch.setenv("RESEND_API_KEY", "test-api-key")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "Bulk Messages <verify@example.com>")
    monkeypatch.setenv("PUBLIC_APP_URL", "https://bulk-messages.example.com")
    response = MagicMock()
    response.__enter__.return_value.status = 200

    with patch("backend.email_service.urlopen", return_value=response) as urlopen:
        send_verification_email(email="user@example.com", token="verification-token")

    request = urlopen.call_args.args[0]
    assert request.full_url == "https://api.resend.com/emails"
    assert request.get_header("Authorization") == "Bearer test-api-key"
    assert json.loads(request.data) == {
        "from": "Bulk Messages <verify@example.com>",
        "to": ["user@example.com"],
        "subject": "Verify your Bulk Messages account",
        "text": (
            "Verify your Bulk Messages account by opening this link:\n\n"
            "https://bulk-messages.example.com/?verify=verification-token\n\n"
            "This link expires in 24 hours. If you did not create this account, "
            "you can ignore this email."
        ),
    }


def test_resend_requires_sender_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RESEND_API_KEY", "test-api-key")
    monkeypatch.delenv("RESEND_FROM_EMAIL", raising=False)

    with pytest.raises(EmailConfigurationError, match="RESEND_FROM_EMAIL"):
        send_verification_email(email="user@example.com", token="verification-token")


def test_resend_delivery_error_is_wrapped_without_exposing_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RESEND_API_KEY", "test-api-key")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "verify@example.com")

    with patch("backend.email_service.urlopen", side_effect=URLError("connection failed")):
        with pytest.raises(RuntimeError, match="through Resend") as error:
            send_verification_email(email="user@example.com", token="verification-token")

    assert "test-api-key" not in str(error.value)


def test_resend_provider_error_is_logged_without_exposing_api_key(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("RESEND_API_KEY", "test-api-key")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "verify@example.com")
    response = HTTPError(
        "https://api.resend.com/emails",
        403,
        "Forbidden",
        {},
        BytesIO(b'{"name":"validation_error","message":"domain is not verified"}'),
    )

    with patch("backend.email_service.urlopen", side_effect=response):
        with pytest.raises(RuntimeError, match="through Resend"):
            send_verification_email(email="user@example.com", token="verification-token")

    assert "http_status=403" in caplog.text
    assert "domain is not verified" in caplog.text
    assert "test-api-key" not in caplog.text


def test_verification_email_uses_sendgrid_single_sender_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENDGRID_API_KEY", "test-sendgrid-key")
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", "Bulk Messages <owner@gmail.com>")
    monkeypatch.setenv("PUBLIC_APP_URL", "https://bulk-messages.example.com")
    response = MagicMock()
    response.__enter__.return_value.status = 202

    with patch("backend.email_service.urlopen", return_value=response) as urlopen:
        send_verification_email(email="user@example.com", token="verification-token")

    request = urlopen.call_args.args[0]
    assert request.full_url == "https://api.sendgrid.com/v3/mail/send"
    assert request.get_header("Authorization") == "Bearer test-sendgrid-key"
    assert json.loads(request.data) == {
        "personalizations": [{"to": [{"email": "user@example.com"}]}],
        "from": {"email": "owner@gmail.com", "name": "Bulk Messages"},
        "subject": "Verify your Bulk Messages account",
        "content": [
            {
                "type": "text/plain",
                "value": (
                    "Verify your Bulk Messages account by opening this link:\n\n"
                    "https://bulk-messages.example.com/?verify=verification-token\n\n"
                    "This link expires in 24 hours. If you did not create this account, "
                    "you can ignore this email."
                ),
            }
        ],
    }


def test_sendgrid_requires_sender_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SENDGRID_API_KEY", "test-sendgrid-key")
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", "Bulk Messages")

    with pytest.raises(EmailConfigurationError, match="SENDGRID_FROM_EMAIL"):
        send_verification_email(email="user@example.com", token="verification-token")
