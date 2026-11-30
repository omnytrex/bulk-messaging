from __future__ import annotations

import os
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import urlencode


class EmailConfigurationError(RuntimeError):
    pass


def send_verification_email(*, email: str, token: str) -> None:
    host = os.getenv("SMTP_HOST", "").strip()
    sender = os.getenv("SMTP_FROM_EMAIL", "").strip()
    if not host or not sender:
        raise EmailConfigurationError("SMTP_HOST and SMTP_FROM_EMAIL must be configured.")

    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError as exc:
        raise EmailConfigurationError("SMTP_PORT must be a valid port number.") from exc

    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    if bool(username) != bool(password):
        raise EmailConfigurationError("Set both SMTP_USERNAME and SMTP_PASSWORD, or leave both blank.")

    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8501").strip().rstrip("/")
    verification_url = f"{app_url}/?{urlencode({'verify': token})}"
    message = EmailMessage()
    message["Subject"] = "Verify your Relay account"
    message["From"] = sender
    message["To"] = email
    message.set_content(
        "Verify your Relay account by opening this link:\n\n"
        f"{verification_url}\n\n"
        "This link expires in 24 hours. If you did not create this account, you can ignore this email."
    )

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
        raise RuntimeError("Could not send the verification email. Check the SMTP configuration.") from exc
