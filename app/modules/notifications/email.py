"""Rendering (Jinja2, HTML auto-escaped) and sending (SMTP or console) of emails."""

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid
from functools import lru_cache
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)
TEMPLATES = Path(__file__).parent / "templates"


@lru_cache
def _env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(["html"]),  # customer names/addresses can't inject HTML
        undefined=StrictUndefined,  # a missing variable is a bug, not a blank in a customer email
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["money"] = lambda v: f"Rs {float(v):,.0f}"
    return env


def render(template: str, context: dict[str, Any]) -> tuple[str, str, str]:
    """Returns (subject, text body, html body) for templates/<template>.{subject,txt,html}."""
    frontend = get_settings().frontend_url.rstrip("/")
    ctx = {
        "brand": "Bazarify",
        "frontend_url": frontend,
        "logo_url": f"{frontend}/images/brand/logo-email.png",
        **context,
    }
    env = _env()
    subject = env.get_template(f"{template}.subject").render(ctx).strip()
    return (
        subject,
        env.get_template(f"{template}.txt").render(ctx),
        env.get_template(f"{template}.html").render(ctx),
    )


def build_message(to: str, subject: str, text: str, html: str | None) -> EmailMessage:
    s = get_settings()
    msg = EmailMessage()
    msg["From"] = s.email_from
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain="bazarify.app")
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg


class EmailSendError(Exception):
    def __init__(self, message: str, *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent  # e.g. recipient refused: retrying won't help


def _smtp_send(msg: EmailMessage) -> None:
    s = get_settings()
    context = ssl.create_default_context()
    try:
        if s.smtp_ssl:
            server: smtplib.SMTP = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=20, context=context)
        else:
            server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20)
        with server:
            if s.smtp_starttls and not s.smtp_ssl:
                server.starttls(context=context)
            if s.smtp_username and s.smtp_password:
                server.login(s.smtp_username, s.smtp_password.get_secret_value())
            server.send_message(msg)
    except smtplib.SMTPRecipientsRefused as exc:
        raise EmailSendError(f"recipient refused: {exc}", permanent=True) from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise EmailSendError(f"{type(exc).__name__}: {exc}") from exc


async def send(msg: EmailMessage) -> None:
    if get_settings().email_backend == "console":
        log.info("email_console", to=msg["To"], subject=msg["Subject"])
        return
    await asyncio.to_thread(_smtp_send, msg)
