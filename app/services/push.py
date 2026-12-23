import asyncio
import json
import logging
import os
from sqlalchemy.orm import Session

from app.models import PushSubscription

logger = logging.getLogger(__name__)


def get_vapid_public_key() -> str:
    return os.getenv("VAPID_PUBLIC_KEY", "").strip()


def get_vapid_private_key() -> str:
    raw = os.getenv("VAPID_PRIVATE_KEY", "").strip().strip('"').strip("'")
    return raw.replace("\\n", "\n")


def get_vapid_subject() -> str:
    return os.getenv("VAPID_SUBJECT", "mailto:admin@miturnoflow.vercel.app").strip()


def _send_single_webpush(subscription_info: dict, payload_str: str, vapid_private_key: str, subject: str) -> int | None:
    """Envía un Web Push síncrono y retorna HTTP status en error (404/410 si venció)."""
    from pywebpush import WebPushException, webpush

    try:
        webpush(
            subscription_info=subscription_info,
            data=payload_str,
            vapid_private_key=vapid_private_key,
            vapid_claims={"sub": subject},
            timeout=5,
        )
        return 200
    except WebPushException as exc:
        status_code = exc.response.status_code if exc.response is not None else None
        logger.warning(f"Error enviando Web Push (status={status_code}): {exc}")
        return status_code
    except Exception as exc:
        logger.warning(f"Error inesperado enviando Web Push: {exc}")
        return None


def _cleanup_expired_subscriptions(db: Session, expired_ids: list[int]):
    if not expired_ids:
        return
    try:
        db.query(PushSubscription).filter(PushSubscription.id.in_(expired_ids)).delete(
            synchronize_session=False
        )
        db.commit()
    except Exception as exc:
        logger.error(f"Error limpiando suscripciones push expiradas: {exc}")
        db.rollback()


def send_push_to_tenant(
    db: Session,
    tenant_id: int,
    title: str,
    body: str,
    url: str = "/admin",
) -> int:
    """Envía una notificación Web Push síncrona a todos los dispositivos suscriptos de un tenant."""
    vapid_private_key = get_vapid_private_key()
    vapid_public_key = get_vapid_public_key()
    if not vapid_private_key or not vapid_public_key:
        logger.info("VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY no configuradas; se omite Web Push.")
        return 0

    subscriptions = db.query(PushSubscription).filter(PushSubscription.tenant_id == tenant_id).all()
    if not subscriptions:
        return 0

    payload_str = json.dumps({"title": title, "body": body, "url": url}, ensure_ascii=False)
    subject = get_vapid_subject()
    sent_count = 0
    expired_ids = []

    for sub in subscriptions:
        sub_info = {
            "endpoint": sub.endpoint,
            "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
        }
        status = _send_single_webpush(sub_info, payload_str, vapid_private_key, subject)
        if status == 200:
            sent_count += 1
        elif status in (404, 410):
            expired_ids.append(sub.id)

    _cleanup_expired_subscriptions(db, expired_ids)
    return sent_count


async def notify_tenant_push(
    db: Session,
    tenant_id: int,
    title: str,
    body: str,
    url: str = "/admin",
) -> int:
    """Envía notificaciones Web Push de forma no bloqueante desde handlers async."""
    vapid_private_key = get_vapid_private_key()
    vapid_public_key = get_vapid_public_key()
    if not vapid_private_key or not vapid_public_key:
        logger.info("VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY no configuradas; se omite Web Push.")
        return 0

    subscriptions = db.query(PushSubscription).filter(PushSubscription.tenant_id == tenant_id).all()
    if not subscriptions:
        return 0

    sub_items = [
        (sub.id, {"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}})
        for sub in subscriptions
    ]
    payload_str = json.dumps({"title": title, "body": body, "url": url}, ensure_ascii=False)
    subject = get_vapid_subject()

    def _dispatch_all() -> tuple[int, list[int]]:
        sent = 0
        expired = []
        for sub_id, sub_info in sub_items:
            status = _send_single_webpush(sub_info, payload_str, vapid_private_key, subject)
            if status == 200:
                sent += 1
            elif status in (404, 410):
                expired.append(sub_id)
        return sent, expired

    sent_count, expired_ids = await asyncio.to_thread(_dispatch_all)
    _cleanup_expired_subscriptions(db, expired_ids)
    return sent_count
