"""Email: forgot/reset password, order emails, outbox delivery over real SMTP, retries."""

import re
import socket
import uuid
from email import message_from_bytes
from email.message import Message
from typing import Any

import pytest
from aiosmtpd.controller import Controller
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import get_settings
from app.modules.notifications.models import Notification, NotificationStatus
from app.modules.notifications.service import MAX_ATTEMPTS, deliver
from app.modules.orders.fulfilment import FulfilmentService
from tests.integration.test_orders import _place, _variant, _vendor

API = "/api/v1"


class Inbox:
    def __init__(self) -> None:
        self.messages: list[Message] = []

    async def handle_DATA(self, server: Any, session: Any, envelope: Any) -> str:
        self.messages.append(message_from_bytes(envelope.content))
        return "250 OK"


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A real SMTP server on localhost; the app is pointed at it."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    inbox = Inbox()
    controller = Controller(inbox, hostname="127.0.0.1", port=port)
    controller.start()
    s = get_settings()
    for k, v in {
        "email_backend": "smtp",
        "smtp_host": "127.0.0.1",
        "smtp_port": port,
        "smtp_starttls": False,
    }.items():
        monkeypatch.setattr(s, k, v)
    yield inbox
    controller.stop()


async def _outbox(sm: Any, **where: Any) -> list[Notification]:
    async with sm() as s:
        q = select(Notification).order_by(Notification.created_at)
        for k, v in where.items():
            q = q.where(getattr(Notification, k) == v)
        return list(await s.scalars(q))


async def _send_all(sm: Any, ids: list[uuid.UUID]) -> list[NotificationStatus]:
    out = []
    for nid in ids:
        async with sm() as s:
            out.append(await deliver(s, nid))
            await s.commit()
    return out


def _body(msg: Message, subtype: str) -> str:
    for part in msg.walk():
        if part.get_content_type() == f"text/{subtype}":
            return str(part.get_payload(decode=True).decode())  # type: ignore[union-attr]
    return ""


async def test_forgot_and_reset_password(client: AsyncClient, sessionmaker: Any, smtp: Inbox) -> None:
    email = f"reset-{uuid.uuid4().hex[:6]}@example.com"
    await client.post(
        f"{API}/auth/register", json={"email": email, "password": "old-password-1", "full_name": "Hina Raza"}
    )
    session_tokens = (
        await client.post(f"{API}/auth/login", json={"email": email, "password": "old-password-1"})
    ).json()

    unknown = await client.post(f"{API}/auth/forgot-password", json={"email": "nobody@example.com"})
    known = await client.post(f"{API}/auth/forgot-password", json={"email": email})
    assert (
        unknown.status_code == known.status_code == 202 and unknown.json() == known.json()
    )  # no enumeration
    assert await _outbox(sessionmaker, to_address="nobody@example.com") == []

    queued = await _outbox(sessionmaker, to_address=email)
    assert [n.template for n in queued] == ["password_reset"]
    assert await _send_all(sessionmaker, [queued[0].id]) == [NotificationStatus.SENT]

    msg = smtp.messages[-1]
    assert msg["To"] == email and "Reset your Bazarify password" in msg["Subject"]
    text, html = _body(msg, "plain"), _body(msg, "html")
    assert "Hi Hina" in text and "Choose a new password" in html
    token = re.search(r"reset-password\?token=([\w-]+)", text).group(1)  # type: ignore[union-attr]
    sent = (await _outbox(sessionmaker, to_address=email))[0]
    assert sent.body_text is None and sent.body_html is None  # one-time link not kept in the DB

    r = await client.post(
        f"{API}/auth/reset-password", json={"token": token, "new_password": "new-password-1"}
    )
    assert r.status_code == 204
    assert (
        await client.post(f"{API}/auth/refresh", json={"refresh_token": session_tokens["refresh_token"]})
    ).status_code == 401
    assert (
        await client.post(f"{API}/auth/login", json={"email": email, "password": "new-password-1"})
    ).status_code == 200
    again = await client.post(
        f"{API}/auth/reset-password", json={"token": token, "new_password": "third-password-1"}
    )
    assert again.status_code == 401  # single use


async def test_order_emails_escape_input_and_follow_status(
    client: AsyncClient, sessionmaker: Any, smtp: Inbox, sent_tasks: list[Any]
) -> None:
    vendor, _ = await _vendor(sessionmaker, 4_000_001, "150")
    variant, _, _ = await _variant(sessionmaker, vendor)
    email = f"buyer-{uuid.uuid4().hex[:6]}@example.com"
    r = await client.post(
        f"{API}/checkout/orders",
        json={
            "items": [{"variant_id": variant, "quantity": 2}],
            "customer": {"name": "<b>Zara</b> Khan", "phone": "03001234567", "email": email,
                         "address_line": "House 1, Street 2", "city": "Lahore"},
        },
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )  # fmt: skip
    order = r.json()
    placed = await _outbox(sessionmaker, to_address=email)
    assert [n.template for n in placed] == ["order_placed"]
    await _send_all(sessionmaker, [placed[0].id])
    msg = smtp.messages[-1]
    html, text = _body(msg, "html"), _body(msg, "plain")
    assert order["number"] in msg["Subject"]
    assert "<b>Zara" not in html and "&lt;b&gt;Zara" in html  # customer input is escaped
    assert f"token={order['tracking_token']}" in text and "Rs 150" in text  # delivery fee shown

    vid = [a[0] for n, a, _ in sent_tasks if n.endswith("submit_vendor_order")][-1]
    async with sessionmaker() as s:
        svc = FulfilmentService(s)
        await svc.submit(uuid.UUID(vid))
        for _ in range(3):  # confirmed -> shipped -> delivered
            await svc.sync(uuid.UUID(vid))
        await s.commit()
    status_mails = [n for n in await _outbox(sessionmaker, to_address=email) if n.template == "order_status"]
    await _send_all(sessionmaker, [n.id for n in status_mails])
    subjects = [m["Subject"] for m in smtp.messages[-len(status_mails) :]]
    assert subjects == [
        f"Order {order['number']}: your order has shipped",
        f"Order {order['number']}: delivered",
    ]


async def test_no_email_without_address_and_failed_delivery_retries(
    client: AsyncClient, sessionmaker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor, _ = await _vendor(sessionmaker, 4_000_101, "100")
    variant, _, _ = await _variant(sessionmaker, vendor)
    order = (await _place(client, [{"variant_id": variant, "quantity": 1}])).json()  # no email given
    async with sessionmaker() as s:
        n = await s.scalar(select(Notification).where(Notification.meta["x"].astext == order["number"]))
    assert n is None

    # SMTP server down: retried, then marked failed with the content dropped.
    s = get_settings()
    monkeypatch.setattr(s, "email_backend", "smtp")
    monkeypatch.setattr(s, "smtp_host", "127.0.0.1")
    monkeypatch.setattr(s, "smtp_port", 1)  # nothing listens there
    email = f"down-{uuid.uuid4().hex[:6]}@example.com"
    await client.post(f"{API}/auth/register", json={"email": email, "password": "some-password-1"})
    await client.post(f"{API}/auth/forgot-password", json={"email": email})
    nid = (await _outbox(sessionmaker, to_address=email))[0].id
    statuses = await _send_all(sessionmaker, [nid] * MAX_ATTEMPTS)
    assert statuses[:-1] == [NotificationStatus.QUEUED] * (MAX_ATTEMPTS - 1)
    assert statuses[-1] == NotificationStatus.FAILED
    final = (await _outbox(sessionmaker, to_address=email))[0]
    assert final.attempts == MAX_ATTEMPTS and final.last_error and final.body_text is None


async def test_staff_reset_link_points_to_portal(client: AsyncClient, sessionmaker: Any) -> None:
    from app.cli import create_super_admin

    email = f"staff-{uuid.uuid4().hex[:6]}@example.com"
    await create_super_admin(email, "staff-password-1")
    await client.post(f"{API}/auth/forgot-password", json={"email": email})
    n = (await _outbox(sessionmaker, to_address=email))[0]
    s = get_settings()
    assert f"{s.portal_url}/reset-password?token=" in (n.body_text or "")
    assert s.frontend_url not in (n.body_text or "")
