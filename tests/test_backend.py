from __future__ import annotations

import hashlib
import hmac
import json
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.database import SessionLocal
from backend.models import Campaign, CampaignRecipient, User
from backend.worker import process_campaign


def create_campaign_for_worker(contact_id: int, phone: str) -> int:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.com"))
        assert user is not None
        campaign = Campaign(
            user_id=user.id,
            template_name="welcome_message",
            language_code="en_US",
            status="queued",
        )
        campaign.recipients.append(
            CampaignRecipient(
                contact_id=contact_id,
                phone=phone,
                parameters=[],
                status="queued",
            )
        )
        db.add(campaign)
        db.commit()
        db.refresh(campaign)
        return campaign.id


def test_public_signup_requires_email_verification(
    client: TestClient,
) -> None:
    sent_emails = []

    def capture_verification(*, email: str, token: str) -> None:
        sent_emails.append({"email": email, "token": token})

    with patch("backend.main.send_verification_email", side_effect=capture_verification):
        registration = client.post(
            "/auth/register",
            json={"email": "new-user@example.com"},
        )
    assert registration.status_code == 202
    assert sent_emails[0]["email"] == "new-user@example.com"

    login_before_verification = client.post(
        "/auth/login",
        json={
            "email": "new-user@example.com",
            "password": "valid-long-password-123",
        },
    )
    assert login_before_verification.status_code == 401

    verification = client.post(
        "/auth/verify-email",
        json={
            "token": sent_emails[0]["token"],
            "password": "valid-long-password-123",
        },
    )
    assert verification.status_code == 200
    assert "verified" in verification.json()["message"].lower()

    login_after_verification = client.post(
        "/auth/login",
        json={
            "email": "new-user@example.com",
            "password": "valid-long-password-123",
        },
    )
    assert login_after_verification.status_code == 200


def test_signup_resend_rotates_verification_token(client: TestClient) -> None:
    sent_tokens = []
    with patch(
        "backend.main.send_verification_email",
        side_effect=lambda *, email, token: sent_tokens.append(token),
    ):
        client.post(
            "/auth/register",
            json={"email": "resend-user@example.com"},
        )
        resent = client.post(
            "/auth/resend-verification",
            json={"email": "resend-user@example.com"},
        )
    assert resent.status_code == 202
    assert len(sent_tokens) == 2
    assert sent_tokens[0] != sent_tokens[1]
    assert client.post(
        "/auth/verify-email",
        json={
            "token": sent_tokens[0],
            "password": "valid-long-password-123",
        },
    ).status_code == 400
    assert client.post(
        "/auth/verify-email",
        json={
            "token": sent_tokens[1],
            "password": "valid-long-password-123",
        },
    ).status_code == 200


def test_login_and_protected_contacts(client: TestClient, auth_headers: dict[str, str]) -> None:
    assert client.get("/contacts").status_code == 401
    assert client.get("/auth/me", headers=auth_headers).json()["email"] == "admin@example.com"


def test_contact_import_upserts_and_validates_e164(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    bad = client.post(
        "/contacts/import",
        headers=auth_headers,
        json={"contacts": [{"phone": "555-0100", "opted_in": True}]},
    )
    assert bad.status_code == 422

    payload = {
        "contacts": [
            {
                "phone": "+14155550123",
                "name": "Alex",
                "opted_in": True,
                "sms_opted_in": True,
                "custom_fields": {"order": "A1"},
            },
            {
                "phone": "+14155550123",
                "name": "Duplicate",
                "opted_in": True,
                "custom_fields": {},
            },
            {
                "phone": "+442079460123",
                "name": "Sam",
                "opted_in": False,
                "custom_fields": {},
            },
        ]
    }
    response = client.post("/contacts/import", headers=auth_headers, json=payload)
    assert response.status_code == 200
    assert response.json()["imported"] == 2
    contacts = client.get("/contacts", headers=auth_headers).json()
    assert len(contacts) == 2
    assert contacts[0]["opted_in"] is True
    assert contacts[0]["sms_opted_in"] is True
    assert contacts[1]["sms_opted_in"] is False


def test_contact_consents_are_updated_independently(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    contact = client.post(
        "/contacts/import",
        headers=auth_headers,
        json={"contacts": [{"phone": "+14155550123"}]},
    ).json()["contacts"][0]

    updated = client.patch(
        f"/contacts/{contact['id']}",
        headers=auth_headers,
        json={"sms_opted_in": True},
    )
    assert updated.status_code == 200
    assert updated.json()["opted_in"] is False
    assert updated.json()["sms_opted_in"] is True

    missing_updates = client.patch(
        f"/contacts/{contact['id']}",
        headers=auth_headers,
        json={},
    )
    assert missing_updates.status_code == 422


def test_automatic_campaign_creation_is_disabled(client: TestClient) -> None:
    response = client.post("/campaigns", json={})
    assert response.status_code == 410
    assert "send it from your phone" in response.json()["detail"]


def test_worker_and_signed_webhook_update_persistent_delivery_status(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    saved = client.post(
        "/contacts/import",
        headers=auth_headers,
        json={
            "contacts": [
                {"phone": "+14155550123", "name": "Alex", "opted_in": True, "custom_fields": {}}
            ]
        },
    ).json()["contacts"][0]
    campaign_id = create_campaign_for_worker(saved["id"], saved["phone"])

    with patch(
        "backend.worker.send_template_message",
        return_value=(True, "wamid.test-message-id", None),
    ) as send_message:
        process_campaign(campaign_id)
        duplicate_result = process_campaign(campaign_id)
    assert duplicate_result["accepted"] == 0
    send_message.assert_called_once()

    body = json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "metadata": {"phone_number_id": "123456789"},
                                "statuses": [
                                    {
                                        "id": "wamid.test-message-id",
                                        "status": "delivered",
                                        "timestamp": "1764400000",
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()
    signature = "sha256=" + hmac.new(
        b"test-meta-app-secret", body, hashlib.sha256
    ).hexdigest()
    response = client.post(
        "/webhooks/whatsapp",
        content=body,
        headers={"X-Hub-Signature-256": signature, "Content-Type": "application/json"},
    )
    assert response.status_code == 200
    campaign = client.get("/campaigns", headers=auth_headers).json()[0]
    assert campaign["recipient_counts"] == {"delivered": 1}

    opt_out_body = json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "metadata": {"phone_number_id": "123456789"},
                                "messages": [
                                    {
                                        "from": "14155550123",
                                        "type": "text",
                                        "text": {"body": " STOP "},
                                    }
                                ],
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()
    opt_out_signature = "sha256=" + hmac.new(
        b"test-meta-app-secret", opt_out_body, hashlib.sha256
    ).hexdigest()
    opt_out_response = client.post(
        "/webhooks/whatsapp",
        content=opt_out_body,
        headers={
            "X-Hub-Signature-256": opt_out_signature,
            "Content-Type": "application/json",
        },
    )
    assert opt_out_response.status_code == 200
    contacts = client.get("/contacts", headers=auth_headers).json()
    assert contacts[0]["opted_in"] is False


def test_worker_skips_contacts_whose_consent_was_withdrawn(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    saved = client.post(
        "/contacts/import",
        headers=auth_headers,
        json={
            "contacts": [
                {"phone": "+14155550123", "name": "Alex", "opted_in": True, "custom_fields": {}}
            ]
        },
    ).json()["contacts"][0]
    campaign_id = create_campaign_for_worker(saved["id"], saved["phone"])
    client.patch(
        f"/contacts/{saved['id']}",
        headers=auth_headers,
        json={"opted_in": False},
    )
    with patch("backend.worker.send_template_message") as send_message:
        process_campaign(campaign_id)
    send_message.assert_not_called()
    recipients = client.get(
        f"/campaigns/{campaign_id}/recipients",
        headers=auth_headers,
    ).json()
    assert recipients[0]["status"] == "cancelled"


def test_webhook_rejects_bad_signature(client: TestClient) -> None:
    response = client.post(
        "/webhooks/whatsapp",
        content=b'{"entry":[]}',
        headers={"X-Hub-Signature-256": "sha256=invalid"},
    )
    assert response.status_code == 401


def test_webhook_get_verification(client: TestClient) -> None:
    response = client.get(
        "/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "test-webhook-verify-token",
            "hub.challenge": "challenge-value",
        },
    )
    assert response.status_code == 200
    assert response.text == "challenge-value"
