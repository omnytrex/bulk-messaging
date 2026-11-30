import os

from celery import Celery

celery_app = Celery(
    "bulk_messages",
    broker=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
    include=["backend.worker"],
)
celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
)
