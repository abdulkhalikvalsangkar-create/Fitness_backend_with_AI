"""Change email: request/resend/confirm with a 5-digit code."""

import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("JWT_SECRET", "test-secret-for-email-change-32-bytes!!!")

from apps.api import app_actions
from apps.api.actions import action_names
from apps.api.main import PUBLIC_ACTIONS
from apps.api.security import Principal
from packages.auth import email_change as ec
from packages.auth.email_change import EmailChangeService
from packages.auth.firebase import EmailInUse
from packages.auth.password_reset import ResetError

DDL = [
    """
    CREATE TABLE email_change_otp (
      user_id TEXT PRIMARY KEY, new_email_hash TEXT NOT NULL, otp_hash TEXT NOT NULL,
      expires_at TIMESTAMP NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
      sends_in_window INTEGER NOT NULL DEFAULT 1, window_started_at TIMESTAMP NOT NULL,
      last_sent_at TIMESTAMP NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE app_user (
      user_id TEXT PRIMARY KEY, external_id TEXT, email TEXT, locale TEXT DEFAULT 'en',
      jurisdiction TEXT DEFAULT 'IN', status TEXT DEFAULT 'active', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
]

USER = "user-1"
UID = "firebase-uid-1"
CURRENT = "old@example.com"
NEW = "New.Address@Example.com"
NEW_NORMAL = "new.address@example.com"


class FakeFirebase:
    def __init__(self) -> None:
        self.account = {"email": CURRENT, "has_password": True, "disabled": False}
        self.taken: set[str] = set()
        self.updated: list[tuple[str, str]] = []
        self.fail_update = False

    def get_account(self, uid: str):
        return self.account if uid == UID else None

    def email_exists(self, email: str) -> bool:
        return email in self.taken

    def set_email(self, uid: str, email: str) -> None:
        if self.fail_update:
            raise RuntimeError("firebase down")
        if email in self.taken:
            raise EmailInUse(email)
        self.updated.append((uid, email))


class EmailChangeTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            for statement in DDL:
                conn.execute(text(statement))
            conn.execute(
                text("INSERT INTO app_user (user_id, external_id, email) VALUES (:u, :x, :e)"),
                {"u": USER, "x": UID, "e": CURRENT},
            )
        self.session = sessionmaker(bind=engine)()
        self.addCleanup(self.session.close)

        self.firebase = FakeFirebase()
        self.sent: list[tuple[str, str, str]] = []
        self.mail_ok = True

        def fake_send(to: str, subject: str, body: str) -> bool:
            if not self.mail_ok:
                return False
            self.sent.append((to, subject, body))
            return True

        patches = [
            mock.patch("packages.auth.firebase.get_account", self.firebase.get_account),
            mock.patch("packages.auth.firebase.email_exists", self.firebase.email_exists),
            mock.patch("packages.auth.firebase.set_email", self.firebase.set_email),
            mock.patch.object(ec.mailer, "send_email", fake_send),
            mock.patch.object(ec.mailer, "configured", return_value=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    # -- helpers ----------------------------------------------------------

    def svc(self, minutes: float = 0) -> EmailChangeService:
        return EmailChangeService(self.session, now=datetime.now(timezone.utc) + timedelta(minutes=minutes))

    def last_code(self) -> str:
        return re.search(r"code is (\d{5})", self.sent[-1][2]).group(1)

    def issue(self, minutes: float = 0) -> str:
        self.svc(minutes).request_code(USER, NEW)
        return self.last_code()

    def expire_cooldown(self) -> None:
        self.session.execute(
            text("UPDATE email_change_otp SET last_sent_at = :t"),
            {"t": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)},
        )

    def stored_email(self) -> str:
        return self.session.execute(text("SELECT email FROM app_user WHERE user_id = :u"), {"u": USER}).scalar()

    def assert_error(self, status: int, fn, *args) -> ResetError:
        with self.assertRaises(ResetError) as ctx:
            fn(*args)
        self.assertEqual(ctx.exception.status, status)
        return ctx.exception

    # -- request ----------------------------------------------------------

    def test_request_sends_a_five_digit_code_to_the_new_address(self) -> None:
        result = self.svc().request_code(USER, NEW)
        self.assertEqual(result, {"sent": True, "otp_length": 5, "expires_in": 600, "resend_after": 60})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], NEW_NORMAL)  # the NEW address, normalised
        self.assertRegex(self.sent[0][2], r"code is \d{5}")

    def test_code_is_not_stored_in_plain_text(self) -> None:
        code = self.issue()
        stored = self.session.execute(text("SELECT otp_hash, new_email_hash FROM email_change_otp")).one()
        self.assertNotIn(code, "".join(stored))
        self.assertNotIn("example.com", "".join(stored))

    def test_google_or_apple_only_account_is_rejected(self) -> None:
        self.firebase.account["has_password"] = False
        err = self.assert_error(400, self.svc().request_code, USER, NEW)
        self.assertIn("email and password", err.message)
        self.assertEqual(self.sent, [])

    def test_invalid_email_is_rejected(self) -> None:
        for bad in ("", "not-an-email", None, "a@b", "x" * 300 + "@example.com"):
            self.assert_error(400, self.svc().request_code, USER, bad)

    def test_same_email_is_rejected_in_any_case(self) -> None:
        err = self.assert_error(400, self.svc().request_code, USER, "  OLD@example.com ")
        self.assertIn("same as the current", err.message)
        self.assertEqual(self.sent, [])

    def test_already_registered_email_is_rejected(self) -> None:
        self.firebase.taken.add(NEW_NORMAL)
        err = self.assert_error(400, self.svc().request_code, USER, NEW)
        self.assertIn("already in use", err.message)
        self.assertEqual(self.sent, [])

    def test_disabled_or_missing_account_is_rejected(self) -> None:
        self.firebase.account["disabled"] = True
        self.assert_error(400, self.svc().request_code, USER, NEW)
        self.session.execute(text("UPDATE app_user SET external_id = NULL"))
        self.firebase.account["disabled"] = False
        self.assert_error(400, self.svc().request_code, USER, NEW)

    def test_firebase_down_is_502(self) -> None:
        with mock.patch("packages.auth.firebase.get_account", side_effect=RuntimeError("down")):
            self.assert_error(502, self.svc().request_code, USER, NEW)

    def test_unsendable_mail_fails_and_does_not_start_the_cooldown(self) -> None:
        self.mail_ok = False
        real = ec.get_settings()
        production = mock.Mock(env="production", password_reset=real.password_reset)
        with mock.patch.object(ec, "get_settings", return_value=production):
            self.assert_error(502, self.svc().request_code, USER, NEW)
        self.assertEqual(self.session.execute(text("SELECT COUNT(*) FROM email_change_otp")).scalar(), 0)
        self.mail_ok = True
        self.svc().request_code(USER, NEW)  # not blocked by a cooldown

    def test_unconfigured_email_in_production_is_503(self) -> None:
        real = ec.get_settings()
        fake = mock.Mock(env="production", password_reset=real.password_reset)
        with mock.patch.object(ec.mailer, "configured", return_value=False), mock.patch.object(
            ec, "get_settings", return_value=fake
        ):
            self.assert_error(503, EmailChangeService(self.session).request_code, USER, NEW)

    # -- resend / limits --------------------------------------------------

    def test_resend_is_throttled_by_the_60_second_cooldown(self) -> None:
        self.issue()
        err = self.assert_error(429, self.svc(0.2).request_code, USER, NEW)
        self.assertTrue(0 < err.retry_after <= 60)
        self.svc(2).request_code(USER, NEW)  # after the cooldown it works

    def test_resend_invalidates_the_previous_code(self) -> None:
        first = self.issue()
        second = self.issue(minutes=2)
        if first != second:
            self.assert_error(400, self.svc(2).confirm, USER, NEW, first)
        self.assertTrue(self.svc(2).confirm(USER, NEW, second)["updated"])

    def test_hourly_cap_of_five_codes(self) -> None:
        for i in range(5):
            self.svc(i * 2).request_code(USER, NEW)
        err = self.assert_error(429, self.svc(11).request_code, USER, NEW)
        self.assertIn("too many code requests", err.message)

    # -- confirm ----------------------------------------------------------

    def test_correct_code_updates_firebase_and_our_database(self) -> None:
        code = self.issue()
        result = self.svc().confirm(USER, NEW, code)
        self.assertEqual(result, {"updated": True, "email": NEW_NORMAL})
        self.assertEqual(self.firebase.updated, [(UID, NEW_NORMAL)])
        self.assertEqual(self.stored_email(), NEW_NORMAL)
        self.assertEqual(self.session.execute(text("SELECT COUNT(*) FROM email_change_otp")).scalar(), 0)

    def test_the_code_cannot_be_used_twice(self) -> None:
        code = self.issue()
        self.svc().confirm(USER, NEW, code)
        self.assert_error(400, self.svc().confirm, USER, NEW, code)

    def test_wrong_code_is_400(self) -> None:
        code = self.issue()
        wrong = "00000" if code != "00000" else "11111"
        err = self.assert_error(400, self.svc().confirm, USER, NEW, wrong)
        self.assertEqual(err.message, "invalid or expired code")
        self.assertEqual(self.firebase.updated, [])
        self.assertEqual(self.stored_email(), CURRENT)

    def test_malformed_code_is_400_and_does_not_burn_attempts(self) -> None:
        self.issue()
        for bad in ("", "1234", "123456", "abcde", None):
            self.assert_error(400, self.svc().confirm, USER, NEW, bad)
        attempts = self.session.execute(text("SELECT attempts FROM email_change_otp")).scalar()
        self.assertEqual(attempts, 0)

    def test_expired_code_is_400(self) -> None:
        code = self.issue()
        self.assert_error(400, self.svc(11).confirm, USER, NEW, code)

    def test_no_pending_change_is_400(self) -> None:
        self.assert_error(400, self.svc().confirm, USER, NEW, "12345")

    def test_five_wrong_guesses_lock_even_the_right_code(self) -> None:
        code = self.issue()
        wrong = "00000" if code != "00000" else "11111"
        for _ in range(4):
            self.assert_error(400, self.svc().confirm, USER, NEW, wrong)
        self.assert_error(429, self.svc().confirm, USER, NEW, wrong)  # the 5th retires the code
        self.assert_error(400, self.svc().confirm, USER, NEW, code)  # so even the right one fails
        self.assertEqual(self.firebase.updated, [])

    def test_a_new_code_resets_the_attempt_counter(self) -> None:
        code = self.issue()
        wrong = "00000" if code != "00000" else "11111"
        for _ in range(3):
            self.assert_error(400, self.svc().confirm, USER, NEW, wrong)
        fresh = self.issue(minutes=2)
        self.assertTrue(self.svc(2).confirm(USER, NEW, fresh)["updated"])

    def test_code_for_one_address_cannot_confirm_another(self) -> None:
        code = self.issue()
        self.assert_error(400, self.svc().confirm, USER, "someone.else@example.com", code)
        self.assertEqual(self.firebase.updated, [])

    def test_another_users_code_does_not_work(self) -> None:
        code = self.issue()
        self.assert_error(400, self.svc().confirm, "user-2", NEW, code)

    def test_address_taken_meanwhile_is_rejected_at_confirm(self) -> None:
        code = self.issue()
        self.firebase.taken.add(NEW_NORMAL)
        err = self.assert_error(400, self.svc().confirm, USER, NEW, code)
        self.assertIn("already in use", err.message)
        self.assertEqual(self.stored_email(), CURRENT)

    def test_firebase_failure_is_502_and_the_code_stays_usable(self) -> None:
        code = self.issue()
        self.firebase.fail_update = True
        self.assert_error(502, self.svc().confirm, USER, NEW, code)
        self.assertEqual(self.stored_email(), CURRENT)
        self.firebase.fail_update = False
        self.assertTrue(self.svc().confirm(USER, NEW, code)["updated"])

    def test_social_only_account_cannot_confirm(self) -> None:
        code = self.issue()
        self.firebase.account["has_password"] = False
        self.assert_error(400, self.svc().confirm, USER, NEW, code)
        self.assertEqual(self.firebase.updated, [])


class EmailChangeActionTests(unittest.TestCase):
    def test_actions_are_registered_and_require_authentication(self) -> None:
        names = {"auth.email_change.request", "auth.email_change.resend", "auth.email_change.confirm"}
        for name in names:
            self.assertIn(name, action_names())
            self.assertNotIn(name, PUBLIC_ACTIONS)

    def test_failure_is_committed_before_the_http_error(self) -> None:
        session = mock.Mock()
        with mock.patch.object(EmailChangeService, "confirm", side_effect=ResetError(400, "invalid or expired code")):
            with self.assertRaises(HTTPException) as ctx:
                app_actions.handle_email_change_confirm(
                    {"new_email": NEW, "otp": "00000"}, Principal(user_id=USER), session
                )
        session.commit.assert_called_once()
        self.assertEqual(ctx.exception.status_code, 400)

    def test_retry_after_header_on_429(self) -> None:
        with mock.patch.object(
            EmailChangeService, "request_code", side_effect=ResetError(429, "please wait", retry_after=42)
        ):
            with self.assertRaises(HTTPException) as ctx:
                app_actions.handle_email_change_request({"new_email": NEW}, Principal(user_id=USER), mock.Mock())
        self.assertEqual(ctx.exception.headers, {"Retry-After": "42"})

    def test_response_shapes_and_action_names(self) -> None:
        with mock.patch.object(EmailChangeService, "request_code", return_value={"sent": True}):
            self.assertEqual(
                app_actions.handle_email_change_request({}, Principal(user_id=USER), mock.Mock())["action"],
                "auth.email_change.request",
            )
            self.assertEqual(
                app_actions.handle_email_change_resend({}, Principal(user_id=USER), mock.Mock())["action"],
                "auth.email_change.resend",
            )
        with mock.patch.object(
            EmailChangeService, "confirm", return_value={"updated": True, "email": NEW_NORMAL}
        ):
            result = app_actions.handle_email_change_confirm({}, Principal(user_id=USER), mock.Mock())
        self.assertEqual(
            result, {"action": "auth.email_change.confirm", "updated": True, "email": NEW_NORMAL}
        )


if __name__ == "__main__":
    unittest.main()
