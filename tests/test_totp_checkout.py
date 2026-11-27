import unittest
from decimal import Decimal
from unittest.mock import patch

import pyotp

import index


class TotpCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.client = index.app.test_client()
        with self.client.session_transaction() as customer_session:
            customer_session.update(loggedin=True, role="customer", id_cliente=7)

    def test_totp_secret_is_encrypted_and_can_be_decrypted(self):
        secret = pyotp.random_base32()

        encrypted = index._encrypt_totp_secret(secret)

        self.assertNotEqual(encrypted, secret)
        self.assertEqual(index._decrypt_totp_secret(encrypted), secret)

    def test_totp_verifies_six_digit_code_with_standard_window(self):
        secret = pyotp.random_base32()
        current_code = pyotp.TOTP(secret).now()
        wrong_code = f"{(int(current_code) + 1) % 1000000:06d}"

        self.assertTrue(index._verify_totp(secret, current_code))
        self.assertFalse(index._verify_totp(secret, "not-six"))
        self.assertFalse(index._verify_totp(secret, wrong_code))

    def test_missing_totp_columns_are_identified_for_actionable_checkout_error(self):
        self.assertTrue(index._is_missing_totp_schema_column(
            Exception('column "totp_secret" does not exist'),
        ))
        self.assertTrue(index._is_missing_totp_schema_column(
            Exception("Invalid column name 'totp_enabled'."),
        ))
        self.assertFalse(index._is_missing_totp_schema_column(
            Exception("database connection refused"),
        ))

    def test_checkout_setup_creates_qr_and_manual_secret(self):
        secret = pyotp.random_base32()
        encrypted_secret = index._encrypt_totp_secret(secret)
        with (
            patch.object(pyotp, "random_base32", return_value=secret),
            patch.object(index, "_db_query", side_effect=[
                {"totp_secret": None, "totp_enabled": False},
                None,
                {"totp_secret": encrypted_secret, "totp_enabled": False},
            ]) as db_query,
        ):
            setup = index._totp_setup_for_customer(7, "customer@example.com")

        self.assertFalse(setup["enabled"])
        self.assertEqual(setup["manual_secret"], secret)
        self.assertTrue(setup["qr_data_url"].startswith("data:image/png;base64,"))
        self.assertEqual(db_query.call_count, 3)

    def test_checkout_page_shows_qr_until_authenticator_is_enabled(self):
        items = [{
            "producto": {"imagen_url": "", "nombre": "Modelo"},
            "talla_seleccionada": "8",
            "cantidad": 1,
            "subtotal": Decimal("100.00"),
        }]
        with (
            patch.object(index, "_cart_details", return_value=(items, Decimal("100.00"))),
            patch.object(index, "_db_query", return_value={
                "nombre": "Cliente",
                "apellido": "Prueba",
                "correo": "customer@example.com",
                "telefono": "+525512345678",
            }),
            patch.object(index, "_totp_setup_for_customer", return_value={
                "enabled": False,
                "qr_data_url": "data:image/png;base64,ZmFrZQ==",
                "manual_secret": "MANUALSECRET",
            }),
        ):
            response = self.client.get("/comprar")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"data:image/png;base64,ZmFrZQ==", response.data)
        self.assertIn(b"MANUALSECRET", response.data)
        self.assertIn(b'id="checkout-order-form" hidden', response.data)

    def test_enrollment_enables_totp_only_after_valid_code(self):
        secret = pyotp.random_base32()
        customer = {
            "totp_secret": index._encrypt_totp_secret(secret),
            "totp_enabled": False,
        }

        with (
            patch.object(index, "_db_query", side_effect=[customer, None]) as db_query,
            patch.object(index, "_verify_totp", return_value=True),
        ):
            response = self.client.post(
                "/checkout/totp/activar",
                json={"codigo_totp": "123456"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["enabled"])
        self.assertIn("SET totp_enabled=TRUE", db_query.call_args.args[0])

    def test_purchase_totp_endpoint_requires_valid_current_code(self):
        secret = pyotp.random_base32()
        customer = {
            "totp_secret": index._encrypt_totp_secret(secret),
            "totp_enabled": True,
        }
        with (
            patch.object(index, "_db_query", return_value=customer),
            patch.object(index, "_verify_totp", side_effect=[False, True]),
        ):
            invalid = self.client.post(
                "/checkout/confirmar-totp",
                json={"codigo_totp": "000000"},
            )
            with self.client.session_transaction() as customer_session:
                self.assertNotIn("checkout_totp_verified", customer_session)

            valid = self.client.post(
                "/checkout/confirmar-totp",
                json={"codigo_totp": "123456"},
            )
            with self.client.session_transaction() as customer_session:
                self.assertTrue(customer_session["checkout_totp_verified"])

        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(valid.status_code, 200)


if __name__ == "__main__":
    unittest.main()
