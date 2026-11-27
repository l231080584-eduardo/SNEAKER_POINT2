import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import index


class ResendOtpTests(unittest.TestCase):
    def test_regular_login_entry_clears_stale_otp_and_shows_credentials_form(self):
        client = index.app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["pending_login"] = {
                "id_cliente": 12,
                "nombre": "Test",
                "next": "/",
            }

        response = client.get("/login")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="contrase\xc3\xb1a"', response.data)
        self.assertNotIn(b'id="login-otp-form"', response.data)
        with client.session_transaction() as browser_session:
            self.assertNotIn("pending_login", browser_session)

    def test_pending_login_renders_spanish_segmented_email_code_form(self):
        client = index.app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["pending_login"] = {
                "id_cliente": 12,
                "nombre": "Test",
                "next": "/",
            }

        response = client.get("/login?otp=1")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Confirma tu correo".encode(), response.data)
        self.assertIn("Volver al inicio de sesión".encode(), response.data)
        self.assertIn("Crear una cuenta".encode(), response.data)
        self.assertIn('autocomplete="one-time-code"'.encode(), response.data)
        self.assertEqual(response.data.count(b'class="email-otp-digit"'), 6)
        self.assertNotIn(b'id="contrase\xc3\xb1a"', response.data)

    def test_login_sends_otp_only_after_captcha_solution(self):
        customer = {
            "id_clientes": 12,
            "nombre": "Test",
            "correo": "cruze2968@gmail.com",
            "contraseña": index.generate_password_hash("Password123!"),
        }
        client = index.app.test_client()

        with (
            patch.object(index, "_db_query", return_value=customer),
            patch.object(index, "password_matches", return_value=(True, False)),
            patch.object(index, "_create_otp", return_value=("123456", None)) as create_otp,
            patch.object(index, "_send_email_otp") as send_email,
        ):
            response = client.post("/login", data={
                "correo": "cruze2968@gmail.com",
                "contraseña": "Password123!",
            })
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.location, "/login?captcha=1")
            create_otp.assert_not_called()
            send_email.assert_not_called()

            with client.session_transaction() as browser_session:
                stored = browser_session["customer_login_puzzle"]
                puzzle_id = stored["id"]
                puzzle = json.loads(
                    index._totp_cipher().decrypt(stored["payload"].encode("ascii"))
                )
            response = client.post("/login?captcha=1", data={
                "puzzle_id": puzzle_id,
                "captcha_position": str(puzzle["target"]),
            })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/login?otp=1")
        verification_page = client.get(response.location)
        self.assertIn("Confirma tu correo".encode(), verification_page.data)
        send_email.assert_called_once_with("cruze2968@gmail.com", "123456")
        create_otp.assert_called_once_with(12, "LOGIN_EMAIL")

    def test_provider_mode_calls_resend_with_configured_sender_and_recipient(self):
        response = {"id": "email-test-id"}
        resend_module = SimpleNamespace(
            api_key=None,
            Emails=SimpleNamespace(send=MagicMock(return_value=response)),
        )

        with (
            patch.object(index, "OTP_DELIVERY_MODE", "provider"),
            patch.dict(os.environ, {
                "RESEND_API_KEY": "re_test_key",
                "RESEND_FROM_EMAIL": "Sneaker Point <onboarding@resend.dev>",
            }),
            patch.dict("sys.modules", {"resend": resend_module}),
        ):
            result = index._send_email_otp("cruze2968@gmail.com", "123456")

        self.assertEqual(result, response)
        self.assertEqual(resend_module.api_key, "re_test_key")
        resend_module.Emails.send.assert_called_once_with({
            "from": "Sneaker Point <onboarding@resend.dev>",
            "to": ["cruze2968@gmail.com"],
            "subject": "Tu código de acceso - Sneaker Point",
            "html": "<p>Tu código de verificación es <strong>123456</strong>.</p><p>Caduca en 5 minutos.</p>",
        })


if __name__ == "__main__":
    unittest.main()
