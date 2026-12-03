import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.modules.notifications.email import EmailSendError, build_message, render, send
from app.modules.notifications.models import Notification, NotificationStatus

log = get_logger(__name__)
MAX_ATTEMPTS = 6


def queue_email(
    session: AsyncSession,
    to: str,
    template: str,
    context: dict[str, Any],
    *,
    user_id: uuid.UUID | None = None,
    order_id: uuid.UUID | None = None,
) -> Notification:
    """Add an email to the outbox in the caller's transaction (sent by a worker after commit)."""
    subject, text, html = render(template, context)
    n = Notification(
        id=uuid.uuid4(),
        channel="email",
        template=template,
        to_address=to,
        subject=subject,
        body_text=text,
        body_html=html,
        status=NotificationStatus.QUEUED,
        user_id=user_id,
        order_id=order_id,
        meta={},
    )
    session.add(n)
    return n


async def deliver(session: AsyncSession, notification_id: uuid.UUID) -> NotificationStatus:
    """Send one queued email. Returns the new status (QUEUED again = retry later)."""
    n = await session.get(Notification, notification_id, with_for_update=True)
    if n is None or n.status != NotificationStatus.QUEUED or n.body_text is None:
        return n.status if n else NotificationStatus.FAILED
    n.attempts += 1
    try:
        await send(build_message(n.to_address, n.subject, n.body_text, n.body_html))
    except EmailSendError as exc:
        n.last_error = str(exc)[:1000]
        if exc.permanent or n.attempts >= MAX_ATTEMPTS:
            n.status = NotificationStatus.FAILED
            n.body_text = n.body_html = None  # don't keep one-time links around
            log.error("email_failed", notification=str(n.id), template=n.template, error=n.last_error)
        else:
            log.warning("email_retry", notification=str(n.id), attempt=n.attempts, error=n.last_error)
        return n.status
    n.status = NotificationStatus.SENT
    n.sent_at = func.now()
    n.last_error = None
    n.body_text = n.body_html = None  # sent: drop the content (may contain one-time links)
    return n.status


async def due(session: AsyncSession, limit: int = 100) -> list[uuid.UUID]:
    """Queued emails, oldest first (retries are spaced by the outbox poll interval)."""
    rows = await session.scalars(
        select(Notification.id)
        .where(Notification.status == NotificationStatus.QUEUED)
        .order_by(Notification.created_at)
        .limit(limit)
    )
    return list(rows)
