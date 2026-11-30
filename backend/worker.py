from __future__ import annotations

import time

from sqlalchemy import select, update

from backend.celery_app import celery_app
from backend.database import SessionLocal
from backend.meta import send_template_message
from backend.models import Campaign, CampaignRecipient, Contact


@celery_app.task(name="backend.worker.process_campaign", bind=True, max_retries=0)
def process_campaign(self, campaign_id: int) -> dict[str, int | str]:
    db = SessionLocal()
    sent = 0
    failed = 0
    try:
        claimed = db.execute(
            update(Campaign)
            .where(Campaign.id == campaign_id, Campaign.status.in_(["queued", "processing"]))
            .values(status="processing")
        )
        db.commit()
        if claimed.rowcount != 1:
            return {"campaign_id": campaign_id, "status": "not_pending"}

        recipient_ids = list(
            db.scalars(
                select(CampaignRecipient.id)
                .where(
                    CampaignRecipient.campaign_id == campaign_id,
                    CampaignRecipient.status == "queued",
                )
                .order_by(CampaignRecipient.id)
            )
        )

        for recipient_id in recipient_ids:
            recipient_claim = db.execute(
                update(CampaignRecipient)
                .where(
                    CampaignRecipient.id == recipient_id,
                    CampaignRecipient.status == "queued",
                )
                .values(status="sending")
            )
            db.commit()
            if recipient_claim.rowcount != 1:
                continue
            recipient = db.get(CampaignRecipient, recipient_id)
            campaign = db.get(Campaign, campaign_id)
            if recipient is None or campaign is None:
                continue
            contact = db.get(Contact, recipient.contact_id)
            if contact is None or not contact.opted_in:
                recipient.status = "cancelled"
                recipient.error = "Recipient opt-in was withdrawn before send."
                db.commit()
                continue
            ok, message_id, error = send_template_message(
                recipient=recipient.phone,
                template_name=campaign.template_name,
                language_code=campaign.language_code,
                body_parameters=recipient.parameters,
            )
            if ok:
                recipient.status = "accepted"
                recipient.wa_message_id = message_id
                recipient.error = None
                sent += 1
            else:
                recipient.status = "failed"
                recipient.error = (error or "WhatsApp request failed")[:1000]
                failed += 1
            db.commit()
            if recipient_id != recipient_ids[-1]:
                time.sleep(1)

        campaign = db.get(Campaign, campaign_id)
        if campaign is not None:
            statuses = list(
                db.scalars(
                    select(CampaignRecipient.status).where(
                        CampaignRecipient.campaign_id == campaign_id
                    )
                )
            )
            if statuses and all(status == "failed" for status in statuses):
                campaign.status = "failed"
            elif any(
                status in {"queued", "sending", "accepted", "sent", "delivered", "read"}
                for status in statuses
            ):
                campaign.status = "processing"
            else:
                campaign.status = "completed"
            db.commit()
        return {"campaign_id": campaign_id, "accepted": sent, "failed": failed}
    except Exception:
        db.rollback()
        campaign = db.get(Campaign, campaign_id)
        if campaign is not None:
            campaign.status = "failed"
            db.commit()
        raise
    finally:
        db.close()
