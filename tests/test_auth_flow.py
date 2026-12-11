import os
import re
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

os.environ["APP_ENV"] = "development"
os.environ["SECRET_KEY"] = "test-only-secret-key-that-is-long-enough"
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["RATELIMIT_STORAGE_URI"] = "memory://"

import app as store


class RegistrationOtpFlowTests(unittest.TestCase):
    def setUp(self):
        store.app.config.update(
            TESTING=True,
            WTF_CSRF_ENABLED=True,
            APP_ENV="development",
        )
        self.client = store.app.test_client()
        self.mobile = str(7000000000 + (uuid4().int % 1000000000))
        self.remote_addr = f"198.51.100.{(uuid4().int % 200) + 1}"
        self.sent_messages = []
        self.provider_succeeds = True
        self.sms_patcher = patch.object(
            store,
            "send_sms",
            side_effect=self._send_sms,
        )
        self.sms_patcher.start()

    def tearDown(self):
        self.sms_patcher.stop()
        with store.app.app_context():
            store.OTPChallenge.query.filter_by(mobile=self.mobile).delete()
            store.Customer.query.filter_by(mobile=self.mobile).delete()
            store.db.session.commit()

    def _send_sms(self, phone, message):
        self.sent_messages.append((phone, message))
        return self.provider_succeeds

    def _csrf_token(self, path="/register"):
        response = self.client.get(
            path,
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(response.status_code, 200)
        match = re.search(
            rb'name="csrf_token" value="([^"]+)"',
            response.data,
        )
        self.assertIsNotNone(match)
        return match.group(1).decode("ascii")

    def _register(self, csrf_token=None):
        return self.client.post(
            "/register",
            data={
                "csrf_token": csrf_token or self._csrf_token(),
                "name": "OTP Test Customer",
                "mobile": self.mobile,
                "address": "Test Address",
                "password": "secure-test-password",
                "confirm_password": "secure-test-password",
            },
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )

    def _challenge(self):
        with self.client.session_transaction() as browser_session:
            challenge_id = browser_session.get("register_challenge_id")
        self.assertIsNotNone(challenge_id)
        with store.app.app_context():
            challenge = store.db.session.get(store.OTPChallenge, challenge_id)
            self.assertIsNotNone(challenge)
            return challenge_id, challenge

    def _sent_otp(self, index=-1):
        match = re.search(r"\b(\d{6})\b", self.sent_messages[index][1])
        self.assertIsNotNone(match)
        return match.group(1)

    def test_registration_redirects_to_verification_and_creates_account_after_valid_otp(self):
        response = self._register()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/verify-registration-otp")
        challenge_id, challenge = self._challenge()
        self.assertEqual(challenge.purpose, "register")
        self.assertNotEqual(
            challenge.registration_password,
            "secure-test-password",
        )
        self.assertTrue(
            store.check_password_hash(
                challenge.registration_password,
                "secure-test-password",
            )
        )

        verification_page = self.client.get(
            response.headers["Location"],
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(verification_page.status_code, 200)
        self.assertIn(b"Verify Mobile Number", verification_page.data)
        csrf_token = self._csrf_token("/verify-registration-otp")

        invalid = self.client.post(
            "/verify-registration-otp",
            data={"csrf_token": csrf_token, "otp": "000000"},
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(invalid.status_code, 200)
        self.assertIn(b"Invalid OTP", invalid.data)
        _, challenge = self._challenge()
        self.assertEqual(challenge.attempts, 1)

        verified = self.client.post(
            "/verify-registration-otp",
            data={
                "csrf_token": csrf_token,
                "otp": self._sent_otp(),
            },
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(verified.status_code, 302)
        self.assertEqual(verified.headers["Location"], "/")
        with store.app.app_context():
            customer = store.Customer.query.filter_by(mobile=self.mobile).one()
            self.assertTrue(
                store.check_password_hash(
                    customer.password,
                    "secure-test-password",
                )
            )
            self.assertIsNone(
                store.db.session.get(store.OTPChallenge, challenge_id)
            )
        with self.client.session_transaction() as browser_session:
            self.assertEqual(browser_session["user_mobile"], self.mobile)
            self.assertNotIn("register_challenge_id", browser_session)

    def test_authenticated_session_keeps_pending_registration_challenge(self):
        with self.client.session_transaction() as browser_session:
            browser_session["user_mobile"] = "existing-customer-mobile"

        response = self._register()
        self.assertEqual(response.status_code, 302)

        verification_page = self.client.get(
            response.headers["Location"],
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(verification_page.status_code, 200)
        self.assertIn(b"Verify Mobile Number", verification_page.data)
        self._challenge()

    def test_provider_failure_preserves_pending_data_and_can_be_retried(self):
        self.provider_succeeds = False
        response = self._register()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Unable to send OTP", response.data)
        self.assertIn(b"Retry Sending OTP", response.data)
        _, challenge = self._challenge()
        self.assertTrue(
            store.check_password_hash(
                challenge.registration_password,
                "secure-test-password",
            )
        )

        self.provider_succeeds = True
        response = self.client.post(
            "/resend-registration-otp",
            data={"csrf_token": self._csrf_token()},
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/verify-registration-otp")
        self.assertEqual(len(self.sent_messages), 2)

    def test_expired_otp_can_be_resent_and_previous_code_is_invalidated(self):
        response = self._register()
        self.assertEqual(response.status_code, 302)
        old_otp = self._sent_otp()
        challenge_id, challenge = self._challenge()
        with store.app.app_context():
            challenge = store.db.session.get(store.OTPChallenge, challenge_id)
            challenge.expires_at = datetime.now() - timedelta(seconds=1)
            store.db.session.commit()

        csrf_token = self._csrf_token("/verify-registration-otp")
        expired = self.client.post(
            "/verify-registration-otp",
            data={"csrf_token": csrf_token, "otp": old_otp},
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(expired.status_code, 200)
        self.assertIn(b"OTP expired", expired.data)
        self._challenge()

        resent = self.client.post(
            "/resend-registration-otp",
            data={"csrf_token": csrf_token},
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(resent.status_code, 302)
        new_otp = self._sent_otp()
        self.assertNotEqual(new_otp, old_otp)

        invalidated = self.client.post(
            "/verify-registration-otp",
            data={"csrf_token": csrf_token, "otp": old_otp},
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertIn(b"Invalid OTP", invalidated.data)

        verified = self.client.post(
            "/verify-registration-otp",
            data={"csrf_token": csrf_token, "otp": new_otp},
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(verified.status_code, 302)

    def test_duplicate_mobile_is_rejected_before_sending_otp(self):
        with store.app.app_context():
            store.db.session.add(
                store.Customer(
                    name="Existing Customer",
                    mobile=self.mobile,
                    password=store.generate_password_hash("existing-password"),
                )
            )
            store.db.session.commit()

        response = self._register()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"already registered", response.data)
        self.assertEqual(self.sent_messages, [])

    def test_missing_registration_fields_do_not_create_a_challenge(self):
        response = self.client.post(
            "/register",
            data={
                "csrf_token": self._csrf_token(),
                "name": "OTP Test Customer",
                "mobile": self.mobile,
            },
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Please fill all fields", response.data)
        self.assertEqual(self.sent_messages, [])
        with self.client.session_transaction() as browser_session:
            self.assertNotIn("register_challenge_id", browser_session)

    def test_verification_attempt_limit_can_be_reset_by_resending(self):
        response = self._register()
        self.assertEqual(response.status_code, 302)
        csrf_token = self._csrf_token("/verify-registration-otp")

        for _ in range(5):
            response = self.client.post(
                "/verify-registration-otp",
                data={"csrf_token": csrf_token, "otp": "000000"},
                environ_overrides={"REMOTE_ADDR": self.remote_addr},
            )
            self.assertIn(b"Invalid OTP", response.data)

        locked = self.client.post(
            "/verify-registration-otp",
            data={"csrf_token": csrf_token, "otp": self._sent_otp()},
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertIn(b"Too many incorrect attempts", locked.data)
        self._challenge()

        resent = self.client.post(
            "/resend-registration-otp",
            data={"csrf_token": csrf_token},
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(resent.status_code, 302)
        verified = self.client.post(
            "/verify-registration-otp",
            data={"csrf_token": csrf_token, "otp": self._sent_otp()},
            environ_overrides={"REMOTE_ADDR": self.remote_addr},
        )
        self.assertEqual(verified.status_code, 302)

    def test_database_error_during_challenge_creation_is_reported(self):
        csrf_token = self._csrf_token()

        with patch.object(
            store.db.session,
            "commit",
            side_effect=store.SQLAlchemyError("simulated database failure"),
        ):
            response = self._register(csrf_token)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"database error", response.data)
        self.assertEqual(self.sent_messages, [])


if __name__ == "__main__":
    unittest.main()
