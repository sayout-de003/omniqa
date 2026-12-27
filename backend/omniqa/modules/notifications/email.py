"""Outgoing email. Without OMNIQA_SMTP_URL nothing is sent and `send_email` returns False."""

import re
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import unquote, urlsplit

import structlog

from ...core.config import get_settings

log = structlog.get_logger()


def email_configured() -> bool:
    return bool(get_settings().smtp_url.get_secret_value())


def send_email(to: str, subject: str, body: str) -> bool:
    s = get_settings()
    if not email_configured():
        # The body can hold a one-time link, so it is only printed on a developer's own machine.
        log.warning("email_not_configured", subject=subject, **({"body": body} if s.env == "dev" else {}))
        return False
    msg = EmailMessage()
    msg["From"], msg["To"] = s.email_from, to
    msg["Subject"] = re.sub(r"\s+", " ", subject)[:200]
    msg.set_content(body)
    u = urlsplit(s.smtp_url.get_secret_value())
    tls = ssl.create_default_context()
    if u.scheme == "smtps":
        server = smtplib.SMTP_SSL(u.hostname, u.port or 465, timeout=15, context=tls)
    else:
        server = smtplib.SMTP(u.hostname, u.port or 587, timeout=15)
    with server:
        if u.scheme != "smtps":
            server.starttls(context=tls)
        if u.username:
            server.login(unquote(u.username), unquote(u.password or ""))
        server.send_message(msg)
    return True
