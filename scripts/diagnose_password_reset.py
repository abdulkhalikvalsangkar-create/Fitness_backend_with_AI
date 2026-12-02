"""Why did a password-reset email not arrive?

    python scripts/diagnose_password_reset.py someone@example.com          # look up only
    python scripts/diagnose_password_reset.py someone@example.com --send   # also send a test mail

`auth.password_reset.request` answers `sent: true` for every address on
purpose, so the response cannot say whether a mail went out. This runs the
same steps one by one and prints what each one does. It never prints secrets.
"""

from __future__ import annotations

import smtplib
import sys
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packages.config import get_settings  # noqa: E402


def step(title: str) -> None:
    print(f"\n== {title}")


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print(__doc__)
        return 2
    email = args[0].strip().lower()
    send = "--send" in sys.argv

    cfg = get_settings().mail
    step("1. Mail settings")
    print(f"configured : {cfg.configured}")
    print(f"host       : {cfg.smtp_host!r}")
    print(f"port       : {cfg.smtp_port}")
    print(f"user       : {cfg.smtp_user!r}")
    print(f"from       : {cfg.smtp_from!r}")
    print(f"password   : {'set' if cfg.smtp_password else 'NOT SET'}")

    step(f"2. Firebase account for {email}")
    uid = None
    try:
        from firebase_admin import auth

        from packages.auth import firebase

        firebase._ensure_initialized()
        try:
            record = auth.get_user_by_email(email)
            providers = [p.provider_id for p in record.provider_data]
            print(f"found      : yes (uid {record.uid})")
            print(f"providers  : {providers}")
            print(f"disabled   : {record.disabled}")
            uid = firebase.find_password_user(email)
            print(f"password reset allowed: {uid is not None}")
            if uid is None:
                print("-> NO EMAIL IS SENT for this address: it is disabled or has no email+password "
                      "login (Google/Apple only).")
        except auth.UserNotFoundError:
            print("found      : NO - this email is not a Firebase user")
            print("-> NO EMAIL IS SENT for this address (the response still says sent: true).")
    except Exception as exc:  # noqa: BLE001 - this is a diagnostic
        print(f"Firebase lookup FAILED: {type(exc).__name__}: {exc}")
        print("-> the backend swallows this and sends nothing.")

    step("3. SMTP")
    if not cfg.configured:
        print("SMTP is not configured; nothing can be sent.")
        return 1
    try:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15) as client:
            print("connected  :", client.ehlo()[0])
            code, _ = client.starttls()
            print("starttls   :", code)
            if cfg.smtp_user:
                code, _ = client.login(cfg.smtp_user, cfg.smtp_password)
                print("login      :", code)
            if send:
                message = EmailMessage()
                message["Subject"] = "Password reset diagnostic"
                message["From"] = cfg.smtp_from
                message["To"] = email
                message.set_content("This is a test message from the backend diagnostic. No action needed.")
                refused = client.send_message(message)
                print("send       : accepted by the mail server; refused =", refused or "none")
                print("-> if it still never arrives, the problem is after our server: spam folder, or "
                      "where mail for this domain is routed (see below).")
            else:
                print("(not sending; add --send to send a test mail)")
    except Exception as exc:  # noqa: BLE001
        print(f"SMTP FAILED: {type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
