"""Change email for a signed-in email/password user, confirmed by a 5-digit code.

    request_code -> emails a code to the NEW address (also used for "resend")
    confirm      -> checks the code, then updates Firebase and our own record

Same shape and limits as the forgot-password flow (`password_reset`): 5-digit
code, 10 minute expiry, 60 s resend cooldown, 5 codes per hour, 5 wrong
guesses kill the code. Differences, because the caller is signed in:

* The code is bound to the user *and* the new address, so a code sent to one
  address cannot confirm a change to another.
* Ineligible requests are refused with a reason (Google/Apple-only account,
  same email, address already registered). There is no enumeration concern
  to hide here that an authenticated user could not already learn by trying
  to sign up, and the app needs the reason to show.
* If the code email cannot be sent the request fails (502) instead of
  pretending, and nothing is stored, so the user is not locked out by a
  cooldown for a mail that never left.

Times are passed in from Python and the SQL is portable, so the whole flow is
tested against SQLite.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from packages.auth.password_reset import (
    OTP_LENGTH,
    ResetError,
    _GENERIC_CODE_ERROR,
    _as_datetime,
    _naive_utc,
    email_hash,
    normalise_email,
)
from packages.common import mailer
from packages.config import get_settings

logger = logging.getLogger(__name__)


class EmailChangeService:
    def __init__(self, session: Session, now: Optional[datetime] = None) -> None:
        self.session = session
        self._fixed_now = now
        self.cfg = get_settings().password_reset  # same limits as forgot-password

    # -- helpers ----------------------------------------------------------

    def _now(self) -> datetime:
        return _naive_utc(self._fixed_now or datetime.now(timezone.utc))  # type: ignore[return-value]

    def _otp_hash(self, user_id: str, new_hash: str, otp: str) -> str:
        secret = get_settings().security.jwt_secret
        if not secret:
            raise RuntimeError("JWT_SECRET is not configured")
        return hmac.new(
            secret.encode("utf-8"),
            f"email-change:{user_id}:{new_hash}:{otp}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _get(self, user_id: str) -> Optional[dict[str, Any]]:
        row = self.session.execute(
            text("SELECT * FROM email_change_otp WHERE user_id = :u"), {"u": user_id}
        ).mappings().first()
        if not row:
            return None
        data = dict(row)
        for key in ("expires_at", "window_started_at", "last_sent_at"):
            data[key] = _as_datetime(data.get(key))
        return data

    def _check_eligible(self, user_id: str, new_email: str) -> str:
        """Raise unless this user may change to `new_email`; returns the Firebase uid."""
        from packages.auth import firebase
        from packages.storage.repositories.users import UserRepository

        user = UserRepository(self.session).get(user_id)
        uid = (user or {}).get("external_id")
        if not uid:
            raise ResetError(400, "this account cannot change its email")

        try:
            account = firebase.get_account(str(uid))
        except Exception as exc:
            logger.exception("email change: Firebase lookup failed")
            raise ResetError(502, "could not reach the sign-in service; please try again") from exc

        if account is None or account["disabled"]:
            raise ResetError(400, "this account cannot change its email")
        if not account["has_password"]:
            raise ResetError(
                400, "email can only be changed for accounts that sign in with email and password"
            )
        current = (account["email"] or (user or {}).get("email") or "").lower()
        if new_email == current:
            raise ResetError(400, "the new email is the same as the current email")

        try:
            taken = firebase.email_exists(new_email)
        except Exception as exc:
            logger.exception("email change: Firebase email lookup failed")
            raise ResetError(502, "could not reach the sign-in service; please try again") from exc
        if taken:
            raise ResetError(400, "this email address is already in use")
        return str(uid)

    # -- 1. request / resend ----------------------------------------------

    def request_code(self, user_id: str, raw_new_email: Any) -> dict[str, Any]:
        new_email = normalise_email(raw_new_email)

        if not mailer.configured() and get_settings().env != "development":
            raise ResetError(503, "email delivery is not configured")

        self._check_eligible(user_id, new_email)

        now = self._now()
        row = self._get(user_id)
        sends = 0
        window_started = now
        if row:
            since_last = (now - row["last_sent_at"]).total_seconds()
            if since_last < self.cfg.resend_cooldown_seconds:
                wait = int(self.cfg.resend_cooldown_seconds - since_last) + 1
                raise ResetError(429, "please wait before requesting another code", retry_after=wait)
            if (now - row["window_started_at"]) < timedelta(hours=1):
                sends = int(row["sends_in_window"])
                window_started = row["window_started_at"]
                if sends >= self.cfg.max_sends_per_hour:
                    wait = int((window_started + timedelta(hours=1) - now).total_seconds()) + 1
                    raise ResetError(429, "too many code requests; try again later", retry_after=wait)

        otp = f"{secrets.randbelow(10 ** OTP_LENGTH):0{OTP_LENGTH}d}"
        new_hash = email_hash(new_email)

        # Send first: a code that was stored but never delivered would start
        # the cooldown for nothing.
        minutes = max(1, self.cfg.otp_ttl_seconds // 60)
        sent = mailer.send_email(
            new_email,
            "Confirm your new email address",
            f"Your email change code is {otp}.\n\n"
            f"It expires in {minutes} minutes. If you did not ask to change your email, "
            "you can ignore this message - nothing has changed.",
        )
        if not sent:
            if get_settings().env == "development":
                logger.warning("email change code for %s (dev only, email not sent): %s", new_email, otp)
            else:
                logger.error("email change code could not be sent")
                raise ResetError(502, "could not send the code email; please try again")

        values = {
            "u": user_id,
            "h": new_hash,
            "otp": self._otp_hash(user_id, new_hash, otp),
            "exp": now + timedelta(seconds=self.cfg.otp_ttl_seconds),
            "sends": sends + 1,
            "win": window_started,
            "last": now,
        }
        updated = self.session.execute(
            text(
                "UPDATE email_change_otp SET new_email_hash = :h, otp_hash = :otp, expires_at = :exp, "
                "attempts = 0, sends_in_window = :sends, window_started_at = :win, last_sent_at = :last "
                "WHERE user_id = :u"
            ),
            values,
        ).rowcount
        if not updated:
            self.session.execute(
                text(
                    "INSERT INTO email_change_otp (user_id, new_email_hash, otp_hash, expires_at, "
                    "attempts, sends_in_window, window_started_at, last_sent_at) "
                    "VALUES (:u, :h, :otp, :exp, 0, :sends, :win, :last)"
                ),
                values,
            )

        return {
            "sent": True,
            "otp_length": OTP_LENGTH,
            "expires_in": self.cfg.otp_ttl_seconds,
            "resend_after": self.cfg.resend_cooldown_seconds,
        }

    # -- 2. confirm --------------------------------------------------------

    def confirm(self, user_id: str, raw_new_email: Any, raw_otp: Any) -> dict[str, Any]:
        new_email = normalise_email(raw_new_email)
        otp = str(raw_otp or "").strip()
        if not re.fullmatch(rf"\d{{{OTP_LENGTH}}}", otp):
            raise ResetError(400, _GENERIC_CODE_ERROR)

        now = self._now()
        new_hash = email_hash(new_email)
        row = self._get(user_id)

        if row is None or row["expires_at"] <= now:
            raise ResetError(400, _GENERIC_CODE_ERROR)
        if int(row["attempts"]) >= self.cfg.max_attempts:
            raise ResetError(429, "too many incorrect attempts; request a new code")

        # A different address than the code was sent to counts as a wrong guess.
        matches = hmac.compare_digest(row["new_email_hash"], new_hash) and hmac.compare_digest(
            row["otp_hash"], self._otp_hash(user_id, new_hash, otp)
        )
        if not matches:
            attempts = int(row["attempts"]) + 1
            self.session.execute(
                text(
                    "UPDATE email_change_otp SET attempts = :a, "
                    "expires_at = CASE WHEN :a >= :max THEN :now ELSE expires_at END "
                    "WHERE user_id = :u"
                ),
                {"a": attempts, "max": self.cfg.max_attempts, "now": now, "u": user_id},
            )
            if attempts >= self.cfg.max_attempts:
                raise ResetError(429, "too many incorrect attempts; request a new code")
            raise ResetError(400, _GENERIC_CODE_ERROR)

        # Eligibility again: the account or the address may have changed since.
        uid = self._check_eligible(user_id, new_email)

        from packages.auth import firebase

        try:
            firebase.set_email(uid, new_email)
        except firebase.EmailInUse as exc:
            raise ResetError(400, "this email address is already in use") from exc
        except Exception as exc:
            # The code stays valid so the user can retry the confirm.
            logger.exception("email change: Firebase update failed")
            raise ResetError(502, "could not update the email; please try again") from exc

        self.session.execute(
            text("UPDATE app_user SET email = :e WHERE user_id = :u"), {"e": new_email, "u": user_id}
        )
        self.session.execute(text("DELETE FROM email_change_otp WHERE user_id = :u"), {"u": user_id})
        return {"updated": True, "email": new_email}
