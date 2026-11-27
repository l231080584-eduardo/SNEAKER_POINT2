import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import index


class SessionTimeoutTests(unittest.TestCase):
    def test_idle_timeout_is_one_minute(self):
        self.assertEqual(index.SESSION_IDLE_TIMEOUT, timedelta(minutes=1))

    def test_successful_customer_email_verification_starts_idle_timer(self):
        client = index.app.test_client()
        with client.session_transaction() as browser_session:
            browser_session["pending_login"] = {
                "id_cliente": 7,
                "nombre": "Cliente",
                "next": "/",
            }

        with patch.object(index, "_consume_otp", return_value=(True, "", 200)):
            response = client.post(
                "/login/verificar-otp",
                json={"codigo": "123456"},
            )

        self.assertEqual(response.status_code, 302)
        with client.session_transaction() as browser_session:
            self.assertTrue(browser_session["loggedin"])
            self.assertIsInstance(browser_session["_last_activity"], float)

    def test_provider_session_starts_idle_timer(self):
        provider_client = index.app.test_client()
        provider = {
            "id_proveedor": 5,
            "razon_social": "Proveedor",
            "password_hash": "configured-hash",
            "activo": True,
        }
        with (
            patch.object(index, "_db_query", return_value=provider),
            patch.object(index, "password_matches", return_value=(True, False)),
        ):
            provider_response = provider_client.post("/proveedor/login", data={
                "correo": "provider@example.com",
                "contraseña": "password",
            })

        self.assertEqual(provider_response.status_code, 302)
        with provider_client.session_transaction() as browser_session:
            self.assertEqual(browser_session["role"], "provider")
            self.assertIsInstance(browser_session["_last_activity"], float)

    def test_expired_customer_session_redirects_and_preserves_cart(self):
        client = index.app.test_client()
        last_activity = (
            datetime.now(timezone.utc) - index.SESSION_IDLE_TIMEOUT - timedelta(seconds=1)
        ).timestamp()
        cart = {"12_25": 2}
        with client.session_transaction() as browser_session:
            browser_session.update({
                "loggedin": True,
                "role": "customer",
                "id_cliente": 7,
                "cart": cart,
                "_last_activity": last_activity,
            })

        response = client.get("/")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/login")
        with client.session_transaction() as browser_session:
            self.assertNotIn("loggedin", browser_session)
            self.assertEqual(browser_session["pending_items"], cart)
            self.assertNotIn("_last_activity", browser_session)

    def test_authenticated_request_refreshes_idle_timer(self):
        client = index.app.test_client()
        previous_activity = datetime.now(timezone.utc).timestamp() - 30
        with client.session_transaction() as browser_session:
            browser_session.update({
                "loggedin": True,
                "role": "customer",
                "id_cliente": 7,
                "_last_activity": previous_activity,
            })

        with patch.object(index, "_db_query", return_value=[]):
            response = client.get("/")

        self.assertEqual(response.status_code, 200)
        with client.session_transaction() as browser_session:
            self.assertGreater(browser_session["_last_activity"], previous_activity)

    def test_authenticated_page_schedules_reload_after_idle_timeout(self):
        client = index.app.test_client()
        with client.session_transaction() as browser_session:
            browser_session.update({
                "loggedin": True,
                "role": "customer",
                "id_cliente": 7,
                "_last_activity": datetime.now(timezone.utc).timestamp(),
            })

        with patch.object(index, "_db_query", return_value=[]):
            response = client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"window.location.reload(), 61000", response.data)


if __name__ == "__main__":
    unittest.main()
