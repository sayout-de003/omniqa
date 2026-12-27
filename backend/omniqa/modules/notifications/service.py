"""Notifications: queue in the caller's transaction, deliver later with retries.

Webhook receivers verify `X-OmniQA-Signature: t=<unix>,v1=<hex>` where v1 = HMAC-SHA256(secret, "<t>.<body>").
"""

import hashlib
import hmac
import json
import re
import time
from datetime import timedelta

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...core.config import get_settings
from ...core.crypto import decrypt
from ...db.models import Integration, NotificationDelivery, now
from .email import email_configured, send_email
from .safe_http import DeliveryBlocked, post

log = structlog.get_logger()
KINDS = ("slack", "webhook", "email")
MAX_ATTEMPTS = 6
EVENTS = ("run.completed", "run.failed", "finding.critical", "finding.security", "gate.failed", "repair.approval_requested",
          "quality.weekly_summary", "usage.threshold")


def subscribed(events: list[str], event: str) -> bool:
    return any(e == "*" or e == event or (e.endswith(".*") and event.startswith(e[:-1])) for e in events)


def notify(db: Session, *, organization_id: str, event: str, title: str, body: str, url: str, data: dict) -> None:
    link = url if url.startswith("http") else get_settings().dashboard_url + url
    payload = {"event": event, "title": title, "body": body, "url": link, "data": data, "at": now().isoformat()}
    for target in db.scalars(select(Integration).where(
            Integration.organization_id == organization_id, Integration.kind.in_(KINDS),
            Integration.state == "connected")):
        if subscribed(target.config.get("events", []), event):
            db.add(NotificationDelivery(organization_id=organization_id, integration_id=target.id, event=event,
                                        payload=json.loads(json.dumps(payload, default=str))))


def signature(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def _slack_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _send(target: Integration, delivery: NotificationDelivery) -> None:
    """Raises on failure."""
    p = delivery.payload
    if target.kind == "email":
        if not email_configured():
            raise DeliveryBlocked("Email is not configured on this server.")
        for to in target.config.get("recipients", []):
            send_email(to, f"OmniQA: {p['title']}", f"{p['body']}\n\n{p['url']}")
        return
    secret = json.loads(decrypt(target.organization_id, f"integration:{target.id}", target.secret))
    headers = {"Content-Type": "application/json", "User-Agent": "OmniQA-Webhook/1"}
    if target.kind == "slack":
        text = f"*{_slack_escape(p['title'])}*\n{_slack_escape(p['body'])}\n<{_slack_escape(p['url'])}|Open in OmniQA>"
        body = json.dumps({"text": text}).encode()
    else:
        body = json.dumps({"id": delivery.id, **p}, separators=(",", ":")).encode()
        headers |= {"X-OmniQA-Event": delivery.event, "X-OmniQA-Delivery": delivery.id,
                    "X-OmniQA-Signature": signature(secret["signing_secret"], int(time.time()), body)}
    status = post(secret["url"], body, headers)
    if not 200 <= status < 300:
        raise httpx.HTTPError(f"The receiver answered {status}.")


def deliver_pending(db: Session, limit: int = 50) -> int:
    """Needs a system session: it serves every organisation. Several workers can call it at once.

    A delivery can arrive twice if the process dies after sending; receivers deduplicate on X-OmniQA-Delivery.
    """
    deadline = time.monotonic() + 60
    wait = func.make_interval(0, 0, 0, 0, 0, 0, func.least(30 * func.power(4, NotificationDelivery.attempts), 21600))
    rows = db.execute(
        select(NotificationDelivery, Integration).join(Integration, Integration.id == NotificationDelivery.integration_id)
        .where(NotificationDelivery.status == "pending",
               (NotificationDelivery.attempts == 0) | (NotificationDelivery.updated_at + wait < func.now()))
        .order_by(NotificationDelivery.id).limit(limit).with_for_update(of=NotificationDelivery, skip_locked=True)
    ).all()
    sent = 0
    for delivery, target in rows:
        if time.monotonic() > deadline:
            break  # the rest stays pending
        delivery.attempts += 1
        if target.state != "connected":
            delivery.status, delivery.last_error = "failed", "The target is not connected."
            continue
        try:
            _send(target, delivery)
        except (DeliveryBlocked, httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as e:
            # httpx messages can contain the URL, and a Slack URL is itself a secret.
            delivery.last_error = re.sub(r"https?://\S+", "<url>", str(e))[:500] or type(e).__name__
            if delivery.attempts >= MAX_ATTEMPTS:
                delivery.status = "failed"
                log.warning("notification_failed", delivery_id=delivery.id, kind=target.kind)
        else:
            delivery.status, delivery.delivered, delivery.last_error = "delivered", True, ""
            sent += 1
    db.flush()
    return sent


def purge_old(db: Session, days: int = 30) -> None:
    for row in db.scalars(select(NotificationDelivery).where(
            NotificationDelivery.status != "pending", NotificationDelivery.created_at < now() - timedelta(days=days)
    ).limit(1000)):
        db.delete(row)
