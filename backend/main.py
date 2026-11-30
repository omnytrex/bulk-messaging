from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database import engine, get_db
from backend.email_service import EmailConfigurationError, send_verification_email
from backend.models import Campaign, CampaignRecipient, Contact, User
from backend.security import create_access_token, get_current_user, password_hasher, verify_password

PHONE_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$")
MAX_CONTACTS_PER_IMPORT = 5000
OPT_OUT_KEYWORDS = {"STOP", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REMOVE"}
VERIFICATION_LIFETIME = timedelta(hours=24)
auth_rate_limit_store = Redis.from_url(
    os.getenv("REDIS_URL", "redis://localhost:6379/0"),
    decode_responses=True,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    email = os.getenv("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
    password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD", "")
    if not email or not password or len(password) < 12:
        raise RuntimeError(
            "Set BOOTSTRAP_ADMIN_EMAIL and a BOOTSTRAP_ADMIN_PASSWORD of at least 12 characters."
        )
    if len(os.getenv("JWT_SECRET_KEY", "")) < 32:
        raise RuntimeError("Set JWT_SECRET_KEY to a random value of at least 32 characters.")
    with Session(engine) as db:
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            db.add(
                User(
                    email=email,
                    password_hash=password_hasher.hash(password),
                    email_verified=True,
                )
            )
            db.commit()
        elif not user.email_verified:
            user.email_verified = True
            user.verification_token_hash = None
            user.verification_expires_at = None
            db.commit()
    yield


app = FastAPI(title="Relay WhatsApp backend", version="1.0.0", lifespan=lifespan)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class RegistrationRequest(BaseModel):
    email: EmailStr


class EmailRequest(BaseModel):
    email: EmailStr


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=20, max_length=256)
    password: str = Field(min_length=12, max_length=256)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = 28800


class ContactInput(BaseModel):
    phone: str = Field(min_length=9, max_length=16)
    name: str = Field(default="", max_length=200)
    opted_in: bool = False
    sms_opted_in: bool = False
    custom_fields: dict[str, Any] = Field(default_factory=dict)

    @field_validator("phone")
    @classmethod
    def valid_phone(cls, value: str) -> str:
        normalized = value.strip()
        if not PHONE_PATTERN.fullmatch(normalized):
            raise ValueError("Phone must use international E.164 format, such as +14155550123.")
        return normalized


class ContactImportRequest(BaseModel):
    contacts: list[ContactInput] = Field(min_length=1, max_length=MAX_CONTACTS_PER_IMPORT)


class ContactUpdate(BaseModel):
    opted_in: bool | None = None
    sms_opted_in: bool | None = None


class ContactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    phone: str
    name: str
    opted_in: bool
    sms_opted_in: bool
    custom_fields: dict[str, Any]
    updated_at: datetime


class CampaignResponse(BaseModel):
    id: int
    template_name: str
    language_code: str
    status: str
    created_at: datetime
    recipient_counts: dict[str, int]


class RecipientResponse(BaseModel):
    id: int
    phone: str
    status: str
    error: str | None
    updated_at: datetime


class ImportResponse(BaseModel):
    imported: int
    updated: int
    contacts: list[ContactResponse]


def issue_verification_token(user: User) -> str:
    token = secrets.token_urlsafe(32)
    user.verification_token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    user.verification_expires_at = datetime.now(timezone.utc) + VERIFICATION_LIFETIME
    return token


def enforce_email_rate_limit(email: str, action: str, client_host: str) -> None:
    email_hash = hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()
    host_hash = hashlib.sha256(client_host.encode("utf-8")).hexdigest()
    email_key = f"auth-rate-limit:{action}:email:{email_hash}"
    host_key = f"auth-rate-limit:{action}:host:{host_hash}"
    host_limit = 250 if action == "register" else 100
    try:
        with auth_rate_limit_store.pipeline(transaction=True) as pipeline:
            pipeline.incr(email_key)
            pipeline.expire(email_key, 3600)
            pipeline.incr(host_key)
            pipeline.expire(host_key, 3600)
            email_count, _, host_count, _ = pipeline.execute()
    except RedisError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Sign-up verification is temporarily unavailable. Please try again later.",
        ) from exc
    if email_count > 5 or host_count > host_limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests for this email address. Try again in about an hour.",
            headers={"Retry-After": "3600"},
        )


def send_verification_or_raise(email: str, token: str) -> None:
    try:
        send_verification_email(email=email, token=token)
    except EmailConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account saved, but email verification is not configured. Contact the administrator.",
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account saved, but the verification email could not be sent. Request another email later.",
        ) from exc


@app.get("/health")
def health() -> dict[str, str]:
    with engine.connect() as connection:
        connection.execute(select(1))
    return {"status": "ok"}


@app.post("/auth/register", status_code=status.HTTP_202_ACCEPTED)
def register(
    payload: RegistrationRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    email = str(payload.email).strip().lower()
    client_host = request.client.host if request.client else "unknown"
    enforce_email_rate_limit(email, "register", client_host)
    bootstrap_email = os.getenv("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
    if email == bootstrap_email:
        raise HTTPException(status_code=409, detail="This email address cannot be registered.")

    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(
            email=email,
            password_hash=password_hasher.hash(secrets.token_urlsafe(48)),
        )
        token = issue_verification_token(user)
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            user = db.scalar(select(User).where(User.email == email))
            if user is None or user.email_verified:
                return {"message": "If this address can be registered, a verification email has been sent."}
            token = issue_verification_token(user)
            db.commit()
    elif not user.email_verified:
        token = issue_verification_token(user)
        db.commit()
    else:
        return {"message": "If this address can be registered, a verification email has been sent."}

    send_verification_or_raise(email, token)
    return {"message": "If this address can be registered, a verification email has been sent."}


@app.post("/auth/resend-verification", status_code=status.HTTP_202_ACCEPTED)
def resend_verification(
    payload: EmailRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    email = str(payload.email).strip().lower()
    client_host = request.client.host if request.client else "unknown"
    enforce_email_rate_limit(email, "resend", client_host)
    user = db.scalar(select(User).where(User.email == email))
    if user is None or user.email_verified:
        return {"message": "If this address needs verification, an email has been sent."}
    token = issue_verification_token(user)
    db.commit()
    send_verification_or_raise(email, token)
    return {"message": "If this address needs verification, an email has been sent."}


@app.post("/auth/verify-email")
def verify_email(payload: VerifyEmailRequest, db: Session = Depends(get_db)) -> dict[str, str]:
    token_hash = hashlib.sha256(payload.token.encode("utf-8")).hexdigest()
    user = db.scalar(select(User).where(User.verification_token_hash == token_hash))
    if user is None or user.verification_expires_at is None:
        raise HTTPException(status_code=400, detail="This verification link is invalid or expired.")

    expires_at = user.verification_expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc):
        user.verification_token_hash = None
        user.verification_expires_at = None
        db.commit()
        raise HTTPException(status_code=400, detail="This verification link is invalid or expired.")

    user.email_verified = True
    user.password_hash = password_hasher.hash(payload.password)
    user.verification_token_hash = None
    user.verification_expires_at = None
    db.commit()
    return {"message": "Email verified. You can now sign in."}


@app.post("/auth/login", response_model=TokenResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> TokenResponse:
    email = str(payload.email).lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not user.is_active or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")
    if not user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Verify your email before signing in. Use the resend verification option if needed.",
        )
    return TokenResponse(access_token=create_access_token(user))


@app.get("/auth/me")
def current_user(user: User = Depends(get_current_user)) -> dict[str, str]:
    return {"email": user.email}


@app.get("/contacts", response_model=list[ContactResponse])
def list_contacts(
    opted_in: bool | None = None,
    limit: int = Query(default=5000, ge=1, le=MAX_CONTACTS_PER_IMPORT),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[Contact]:
    query = select(Contact).where(Contact.user_id == user.id).order_by(Contact.name, Contact.phone).limit(limit)
    if opted_in is not None:
        query = query.where(Contact.opted_in.is_(opted_in))
    return list(db.scalars(query))


@app.post("/contacts/import", response_model=ImportResponse)
def import_contacts(
    payload: ContactImportRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportResponse:
    seen: set[str] = set()
    imported = 0
    updated = 0
    try:
        for item in payload.contacts:
            if item.phone in seen:
                continue
            seen.add(item.phone)
            contact = db.scalar(
                select(Contact).where(Contact.user_id == user.id, Contact.phone == item.phone)
            )
            if contact is None:
                contact = Contact(user_id=user.id, phone=item.phone)
                db.add(contact)
                imported += 1
            else:
                updated += 1
            contact.name = item.name.strip()
            contact.opted_in = item.opted_in
            contact.sms_opted_in = item.sms_opted_in
            contact.custom_fields = item.custom_fields
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Could not save duplicate contacts.") from exc

    saved = list(
        db.scalars(
            select(Contact)
            .where(Contact.user_id == user.id, Contact.phone.in_(seen))
            .order_by(Contact.name, Contact.phone)
        )
    )
    return ImportResponse(imported=imported, updated=updated, contacts=saved)


@app.patch("/contacts/{contact_id}", response_model=ContactResponse)
def update_contact_consent(
    contact_id: int,
    payload: ContactUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Contact:
    contact = db.scalar(
        select(Contact).where(Contact.id == contact_id, Contact.user_id == user.id)
    )
    if contact is None:
        raise HTTPException(status_code=404, detail="Contact not found.")
    if payload.opted_in is None and payload.sms_opted_in is None:
        raise HTTPException(status_code=422, detail="Provide at least one consent field to update.")
    if payload.opted_in is not None:
        contact.opted_in = payload.opted_in
    if payload.sms_opted_in is not None:
        contact.sms_opted_in = payload.sms_opted_in
    db.commit()
    db.refresh(contact)
    return contact


def _recipient_counts(db: Session, campaign_id: int) -> dict[str, int]:
    rows = db.execute(
        select(CampaignRecipient.status, func.count(CampaignRecipient.id))
        .where(CampaignRecipient.campaign_id == campaign_id)
        .group_by(CampaignRecipient.status)
    )
    return {str(status_name): int(count) for status_name, count in rows}


@app.post("/campaigns", status_code=status.HTTP_410_GONE)
def create_campaign() -> None:
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Automatic campaign sending is disabled. Prepare each message in the app and send it from your phone.",
    )


@app.get("/campaigns", response_model=list[CampaignResponse])
def list_campaigns(
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[CampaignResponse]:
    campaigns = list(
        db.scalars(
            select(Campaign)
            .where(Campaign.user_id == user.id)
            .order_by(Campaign.created_at.desc())
            .limit(limit)
        )
    )
    return [
        CampaignResponse(
            id=campaign.id,
            template_name=campaign.template_name,
            language_code=campaign.language_code,
            status=campaign.status,
            created_at=campaign.created_at,
            recipient_counts=_recipient_counts(db, campaign.id),
        )
        for campaign in campaigns
    ]


@app.get("/campaigns/{campaign_id}/recipients", response_model=list[RecipientResponse])
def list_campaign_recipients(
    campaign_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[RecipientResponse]:
    campaign = db.scalar(
        select(Campaign).where(Campaign.id == campaign_id, Campaign.user_id == user.id)
    )
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found.")
    recipients = list(
        db.scalars(
            select(CampaignRecipient)
            .where(CampaignRecipient.campaign_id == campaign_id)
            .order_by(CampaignRecipient.id)
        )
    )
    return [
        RecipientResponse(
            id=recipient.id,
            phone=recipient.phone,
            status=recipient.status,
            error=recipient.error,
            updated_at=recipient.updated_at,
        )
        for recipient in recipients
    ]


@app.get("/webhooks/whatsapp")
def verify_whatsapp_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> Response:
    configured_token = os.getenv("WEBHOOK_VERIFY_TOKEN", "")
    if (
        mode == "subscribe"
        and configured_token
        and verify_token
        and hmac.compare_digest(verify_token, configured_token)
        and challenge is not None
    ):
        return Response(content=challenge, media_type="text/plain")
    raise HTTPException(status_code=403, detail="Webhook verification failed.")


@app.post("/webhooks/whatsapp")
async def receive_whatsapp_webhook(request: Request, db: Session = Depends(get_db)) -> dict[str, str]:
    app_secret = os.getenv("META_APP_SECRET", "")
    if not app_secret:
        raise HTTPException(status_code=503, detail="Webhook signature verification is not configured.")
    body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")
    expected = "sha256=" + hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(signature, expected):
        raise HTTPException(status_code=401, detail="Invalid webhook signature.")

    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from exc

    changed = False
    expected_phone_number_id = os.getenv("WA_PHONE_NUMBER_ID", "")
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            metadata = value.get("metadata", {})
            if (
                expected_phone_number_id
                and metadata.get("phone_number_id") != expected_phone_number_id
            ):
                continue
            for update in value.get("statuses", []):
                message_id = update.get("id")
                state = update.get("status")
                if not message_id or state not in {"sent", "delivered", "read", "failed"}:
                    continue
                recipient = db.scalar(
                    select(CampaignRecipient).where(
                        CampaignRecipient.wa_message_id == message_id
                    )
                )
                if recipient is None:
                    continue
                status_order = {"accepted": 0, "sent": 1, "delivered": 2, "read": 3, "failed": 4}
                if status_order.get(state, 0) < status_order.get(recipient.status, 0):
                    continue
                recipient.status = state
                errors = update.get("errors", [])
                if state == "failed" and errors:
                    recipient.error = str(errors[0].get("message", "Delivery failed"))[:1000]
                campaign = db.get(Campaign, recipient.campaign_id)
                if campaign is not None:
                    statuses = list(
                        db.scalars(
                            select(CampaignRecipient.status).where(
                                CampaignRecipient.campaign_id == campaign.id
                            )
                        )
                    )
                    if statuses and all(
                        item in {"failed", "read", "delivered", "cancelled"}
                        for item in statuses
                    ):
                        campaign.status = "failed" if all(item == "failed" for item in statuses) else "completed"
                changed = True
            for message in value.get("messages", []):
                message_type = message.get("type")
                if message_type == "text":
                    text = message.get("text", {}).get("body", "")
                elif message_type == "button":
                    text = message.get("button", {}).get("text", "")
                elif message_type == "interactive":
                    interactive = message.get("interactive", {})
                    text = (
                        interactive.get("button_reply", {}).get("title", "")
                        or interactive.get("list_reply", {}).get("title", "")
                    )
                else:
                    continue
                if str(text).strip().upper() not in OPT_OUT_KEYWORDS:
                    continue
                sender = str(message.get("from", "")).strip()
                sender_phone = sender if sender.startswith("+") else f"+{sender}"
                if not PHONE_PATTERN.fullmatch(sender_phone):
                    continue
                opted_out_contacts = list(
                    db.scalars(
                        select(Contact).where(
                            Contact.phone == sender_phone,
                            Contact.opted_in.is_(True),
                        )
                    )
                )
                for contact in opted_out_contacts:
                    contact.opted_in = False
                changed = changed or bool(opted_out_contacts)
    if changed:
        db.commit()
    return {"status": "ok"}
