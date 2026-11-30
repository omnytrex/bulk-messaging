from __future__ import annotations

import os
from typing import Any

import requests

REQUEST_TIMEOUT = (10, 30)


def send_template_message(
    *,
    recipient: str,
    template_name: str,
    language_code: str,
    body_parameters: list[str],
) -> tuple[bool, str | None, str | None]:
    access_token = os.getenv("WA_ACCESS_TOKEN", "").strip()
    phone_number_id = os.getenv("WA_PHONE_NUMBER_ID", "").strip()
    api_version = os.getenv("WA_API_VERSION", "").strip()
    if not access_token or not phone_number_id or not api_version:
        return False, None, "WhatsApp Cloud API credentials are not configured on the backend."

    template: dict[str, Any] = {
        "name": template_name,
        "language": {"code": language_code},
    }
    if body_parameters:
        template["components"] = [
            {
                "type": "body",
                "parameters": [{"type": "text", "text": value} for value in body_parameters],
            }
        ]
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": recipient,
        "type": "template",
        "template": template,
    }
    url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
    try:
        response = requests.post(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        return False, None, f"Network error contacting WhatsApp: {exc}"

    try:
        result = response.json()
    except ValueError:
        if response.ok:
            return False, None, "WhatsApp returned an unreadable success response."
        return False, None, f"WhatsApp returned HTTP {response.status_code}."

    if not response.ok:
        error = result.get("error", {})
        return False, None, f"HTTP {response.status_code}: {error.get('message', 'Request rejected')}"
    messages = result.get("messages", [])
    message_id = messages[0].get("id") if messages else None
    if not message_id:
        return False, None, "WhatsApp response did not contain a message ID."
    return True, str(message_id), None
