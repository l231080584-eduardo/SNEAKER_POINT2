import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import index


class CustomerLoginCaptchaTests(unittest.TestCase):
    def setUp(self):
        self.client = index.app.test_client()
        self.customer = {
            "id_clientes": 12,
            "nombre": "Cliente",
            "correo": "customer@example.com",
            "contraseña": "configured-hash",
        }

    def _submit_wrong_credentials(self):
        return self.client.post("/login", data={
            "correo": "customer@example.com",
            "contraseña": "wrong-password",
        })

    def _current_puzzle(self):
        with self.client.session_transaction() as browser_session:
            stored = browser_session["customer_login_puzzle"]
            puzzle_id = stored["id"]
            puzzle = json.loads(
                index._totp_cipher().decrypt(stored["payload"].encode("ascii"))
            )
        return puzzle_id, puzzle

    def _submit_valid_credentials(self):
        return self.client.post("/login", data={
            "correo": "customer@example.com",
            "contraseña": "correct-password",
            "next": "/catalogo",
        })

    def test_third_failed_attempt_locks_login_for_three_minutes(self):
        with patch.object(index, "_db_query", return_value=None):
            self._submit_wrong_credentials()
            self._submit_wrong_credentials()
            now = datetime.now(timezone.utc)
            with patch.object(index, "datetime") as clock:
                clock.now.return_value = now
                response = self._submit_wrong_credentials()

        self.assertEqual(response.status_code, 429)
        self.assertIn(b"3 minutos", response.data)
        self.assertIn(b'data-lock-remaining="180.0"', response.data)
        self.assertIn(b"button.disabled = true", response.data)
        self.assertNotIn(b'id="login-puzzle-slider"', response.data)
        with self.client.session_transaction() as browser_session:
            self.assertEqual(browser_session["customer_login_failures"], 3)
            self.assertEqual(
                browser_session["customer_login_blocked_until"],
                now.timestamp() + index.CUSTOMER_LOGIN_LOCK_DURATION.total_seconds(),
            )

        with patch.object(index, "_db_query") as lookup_customer:
            blocked_response = self.client.post("/login", data={
                "correo": "customer@example.com",
                "contraseña": "correct-password",
            })
        self.assertEqual(blocked_response.status_code, 429)
        lookup_customer.assert_not_called()

    def test_expired_lock_clears_attempt_counter_automatically(self):
        with self.client.session_transaction() as browser_session:
            browser_session["customer_login_failures"] = 3
            browser_session["customer_login_blocked_until"] = (
                datetime.now(timezone.utc).timestamp() - 1
            )

        with patch.object(index, "_db_query", return_value=None):
            response = self._submit_wrong_credentials()

        self.assertEqual(response.status_code, 200)
        with self.client.session_transaction() as browser_session:
            self.assertEqual(browser_session["customer_login_failures"], 1)
            self.assertNotIn("customer_login_blocked_until", browser_session)

    def test_valid_credentials_require_captcha_before_otp(self):
        with (
            patch.object(index, "_db_query", return_value=self.customer),
            patch.object(index, "password_matches", return_value=(True, False)),
            patch.object(index, "_create_otp", return_value=("123456", None)) as create_otp,
            patch.object(index, "_send_email_otp") as send_email,
        ):
            response = self._submit_valid_credentials()
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.location, "/login?captcha=1")
            create_otp.assert_not_called()
            send_email.assert_not_called()

            puzzle_id, puzzle = self._current_puzzle()
            background = self.client.get("/login/puzzle/background.png")
            piece = self.client.get("/login/puzzle/piece.png")
            self.assertEqual(background.status_code, 200)
            self.assertEqual(piece.status_code, 200)
            self.assertEqual(background.mimetype, "image/png")
            self.assertEqual(piece.mimetype, "image/png")

            response = self.client.post("/login?captcha=1", data={
                "puzzle_id": puzzle_id,
                "captcha_position": str(puzzle["target"]),
            })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/login?otp=1")
        create_otp.assert_called_once_with(12, "LOGIN_EMAIL")
        send_email.assert_called_once_with("customer@example.com", create_otp.return_value[0])
        with self.client.session_transaction() as browser_session:
            self.assertEqual(browser_session["pending_login"]["id_cliente"], 12)
            self.assertEqual(browser_session["pending_login"]["next"], "/catalogo")
            self.assertNotIn("pending_login_captcha", browser_session)
            self.assertNotIn("customer_login_failures", browser_session)

    def test_failed_captcha_refreshes_challenge_without_rechecking_credentials(self):
        with (
            patch.object(index, "_db_query", return_value=self.customer),
            patch.object(index, "password_matches", return_value=(True, False)),
            patch.object(index, "_create_otp") as create_otp,
            patch.object(index, "_send_email_otp"),
        ):
            response = self._submit_valid_credentials()
            self.assertEqual(response.location, "/login?captcha=1")
            old_puzzle_id, _ = self._current_puzzle()

            with (
                patch.object(index, "_db_query") as lookup_customer,
                patch.object(index, "password_matches") as verify_password,
            ):
                response = self.client.post("/login?captcha=1", data={
                    "puzzle_id": old_puzzle_id,
                    "captcha_position": "0",
                })
                lookup_customer.assert_not_called()
                verify_password.assert_not_called()

            self.assertEqual(response.status_code, 400)
            self.assertIn(b'id="login-puzzle-slider"', response.data)
            new_puzzle_id, _ = self._current_puzzle()
            self.assertNotEqual(new_puzzle_id, old_puzzle_id)
            with self.client.session_transaction() as browser_session:
                self.assertEqual(
                    browser_session["pending_login_captcha"]["id_cliente"],
                    12,
                )
            create_otp.assert_not_called()

    def test_otp_endpoint_rejects_login_before_captcha(self):
        with (
            patch.object(index, "_db_query", return_value=self.customer),
            patch.object(index, "password_matches", return_value=(True, False)),
            patch.object(index, "_create_otp") as create_otp,
            patch.object(index, "_send_email_otp") as send_email,
            patch.object(index, "_consume_otp") as consume_otp,
        ):
            self._submit_valid_credentials()
            response = self.client.post(
                "/login/verificar-otp",
                json={"codigo": "123456"},
            )

        self.assertEqual(response.status_code, 401)
        create_otp.assert_not_called()
        send_email.assert_not_called()
        consume_otp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
