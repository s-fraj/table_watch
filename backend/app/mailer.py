"""E-mail. Uses SMTP when TW_SMTP_HOST is set; otherwise writes the message to data/outbox (development)."""
import logging
import os
import smtplib
import time
from email.message import EmailMessage

from . import config

log = logging.getLogger("tablewatch.mail")


def send_mail(to: str, subject: str, body: str) -> None:
    host = os.environ.get("TW_SMTP_HOST")
    if not host:
        out = config.DATA_DIR / "outbox"
        out.mkdir(exist_ok=True)
        (out / f"{int(time.time() * 1000)}_{to.replace('@', '_at_')}.txt").write_text(f"To: {to}\nSubject: {subject}\n\n{body}\n")
        log.warning("MAIL (dev, not sent) to %s: %s", to, subject)
        return
    msg = EmailMessage()
    msg["From"] = os.environ.get("TW_MAIL_FROM", "TableWatch <no-reply@localhost>")
    msg["To"], msg["Subject"] = to, subject
    msg.set_content(body)
    try:
        port = int(os.environ.get("TW_SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=15) as s:
            if os.environ.get("TW_SMTP_TLS", "1") == "1":
                s.starttls()
            if os.environ.get("TW_SMTP_USER"):
                s.login(os.environ["TW_SMTP_USER"], os.environ.get("TW_SMTP_PASS", ""))
            s.send_message(msg)
    except Exception:
        log.exception("could not send mail to %s", to)  # never break the request because of mail
