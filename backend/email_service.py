from __future__ import annotations

import json
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import parseaddr
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)


class EmailConfigurationError(RuntimeError):
    pass


def send_verification_email(*, email: str, token: str) -> None:
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8501").strip().rstrip("/")
    verification_url = f"{app_url}/?{urlencode({'verify': token})}"
    text = (
        "Verify your Bulk Messages account by opening this link:\n\n"
        f"{verification_url}\n\n"
        "This link expires in 24 hours. If you did not create this account, you can ignore this email."
    )

    sendgrid_api_key = os.getenv("SENDGRID_API_KEY", "").strip()
    if sendgrid_api_key:
        sender = os.getenv("SENDGRID_FROM_EMAIL", "").strip()
        sender_name, sender_email = parseaddr(sender)
        if "@" not in sender_email or any(character.isspace() for character in sender_email):
            raise EmailConfigurationError(
                "SENDGRID_FROM_EMAIL must be a verified sender email address."
            )
        request = Request(
            "https://api.sendgrid.com/v3/mail/send",
            data=json.dumps(
                {
                    "personalizations": [{"to": [{"email": email}]}],
                    "from": {"email": sender_email, **({"name": sender_name} if sender_name else {})},
                    "subject": "Verify your Bulk Messages account",
                    "content": [{"type": "text/plain", "value": text}],
                }
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {sendgrid_api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=20) as response:
                if response.status != 202:
                    raise RuntimeError("The email provider rejected the verification email.")
        except HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = {}
            finally:
                exc.close()
            errors = body.get("errors") if isinstance(body, dict) else None
            provider_message = "No provider message"
            if errors and isinstance(errors[0], dict):
                provider_message = errors[0].get("message", provider_message)
            logger.error(
                "SendGrid rejected verification email (http_status=%s, error=%s)",
                exc.code,
                provider_message,
            )
            raise RuntimeError("Could not send the verification email through SendGrid.") from exc
        except (URLError, OSError, TimeoutError) as exc:
            logger.error(
                "Could not connect to SendGrid (exception_type=%s)",
                type(exc).__name__,
            )
            raise RuntimeError("Could not send the verification email through SendGrid.") from exc
        return

    resend_api_key = os.getenv("RESEND_API_KEY", "").strip()
    if resend_api_key:
        sender = os.getenv("RESEND_FROM_EMAIL", "").strip()
        if not sender:
            raise EmailConfigurationError(
                "RESEND_FROM_EMAIL must be configured when RESEND_API_KEY is set."
            )
        request = Request(
            "https://api.resend.com/emails",
            data=json.dumps(
                {
                    "from": sender,
                    "to": [email],
                    "subject": "Verify your Bulk Messages account",
                    "text": text,
                }
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {resend_api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=20) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError("The email provider rejected the verification email.")
        except HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = {}
            finally:
                exc.close()
            provider_message = (
                body.get("message", "No provider message")
                if isinstance(body, dict)
                else "No provider message"
            )
            logger.error(
                "Resend rejected verification email (http_status=%s, error_name=%s, message=%s)",
                exc.code,
                body.get("name", "unknown") if isinstance(body, dict) else "unknown",
                provider_message,
            )
            raise RuntimeError("Could not send the verification email through Resend.") from exc
        except (URLError, OSError, TimeoutError) as exc:
            logger.error(
                "Could not connect to Resend (exception_type=%s)",
                type(exc).__name__,
            )
            raise RuntimeError("Could not send the verification email through Resend.") from exc
        return

    host = os.getenv("SMTP_HOST", "").strip()
    sender = os.getenv("SMTP_FROM_EMAIL", "").strip()
    if not host or not sender:
        raise EmailConfigurationError(
            "Configure SENDGRID_API_KEY and SENDGRID_FROM_EMAIL, RESEND_API_KEY and "
            "RESEND_FROM_EMAIL, or SMTP_HOST and SMTP_FROM_EMAIL."
        )

    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError as exc:
        raise EmailConfigurationError("SMTP_PORT must be a valid port number.") from exc

    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    if bool(username) != bool(password):
        raise EmailConfigurationError("Set both SMTP_USERNAME and SMTP_PASSWORD, or leave both blank.")

    message = EmailMessage()
    message["Subject"] = "Verify your Relay account"
    message["From"] = sender
    message["To"] = email
    message.set_content(text)

    context = ssl.create_default_context()
    try:
        if os.getenv("SMTP_USE_SSL", "").strip().lower() in {"true", "1", "yes"}:
            with smtplib.SMTP_SSL(host, port, timeout=20, context=context) as server:
                if username:
                    server.login(username, password)
                server.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=20) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                if username:
                    server.login(username, password)
                server.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        logger.error(
            "SMTP verification email failed (exception_type=%s, smtp_code=%s)",
            type(exc).__name__,
            getattr(exc, "smtp_code", None),
        )
        raise RuntimeError("Could not send the verification email. Check the SMTP configuration.") from exc
