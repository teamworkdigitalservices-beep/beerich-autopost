from __future__ import annotations

import logging
import os
import smtplib
from email.message import EmailMessage

logger = logging.getLogger(__name__)


def is_email_configured() -> bool:
    return all(
        os.getenv(key, "").strip()
        for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "ALERT_EMAIL_TO")
    )


def send_email_notification(subject: str, body: str) -> bool:
    """Send an optional SMTP email alert/summary. Returns False if SMTP is not configured."""
    if not is_email_configured():
        logger.info("SMTP email not configured; skipping email notification (%s).", subject)
        return False

    host = os.environ["SMTP_HOST"].strip()
    port = int(os.getenv("SMTP_PORT", "587").strip() or "587")
    user = os.environ["SMTP_USER"].strip()
    password = os.environ["SMTP_PASSWORD"]
    to_raw = os.environ["ALERT_EMAIL_TO"].strip()
    from_addr = os.getenv("SMTP_FROM", user).strip() or user
    recipients = [addr.strip() for addr in to_raw.split(",") if addr.strip()]

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30) as server:
            server.login(user, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as server:
            server.ehlo()
            server.starttls()
            server.login(user, password)
            server.send_message(msg)

    logger.info("Sent email notification to %s: %s", ", ".join(recipients), subject)
    return True
